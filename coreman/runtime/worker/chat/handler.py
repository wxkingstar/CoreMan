"""chat 任务处理器（流水线、请求构造、事件与分类）。

流水线顺序即优先级：机器人停用 → 公告 → 白名单 → 内置命令 → 待答文本答案 / 取消 →
relay 不可用 → 同会话串行 → 会话/提示词/env → 开流 → 组装内容（下载媒体）→ 消费 SSE →
分类收尾。每一步要么放行到下一步，要么就地给用户一个回复并把任务结成终态，绝不留下
「流开着没人收尾」的状态。

组装内容排在开流之后：下载几十兆的附件要十几秒，「正在下载…」得有个思考区写进去，
用户才知道不是卡死了；媒体拿不到就在这里把这一轮结掉，不拿半条消息去问模型。

relay 检查排在最后：公告、拒绝、命令这几条路都不碰 relay，机器人没绑可用实例时它们照样
该答什么答什么，不该被一句「relay 未配置」顶掉。

处理器里只有主流程一条协程：任务心跳（取消的兜底传导与失联判定）由 WorkerService 的
心跳循环统一写，这里不再另起一条。取消（用户 stop / 被新消息替代 / 超时）统一走
`ctx.cancel_event`，消费循环每一轮开头都看一眼；断开 relay 连接就等于让 relay
杀掉那一轮 CLI，所以取消时是 `aclose()` 生成器而不是干等它跑完。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bus import tasks
from coreman.core.db.models import RelayServer, Task
from coreman.core.i18n.messages import msg
from coreman.core.kb import clues
from coreman.core.logging import failure_fields
from coreman.core.work_tasks import recover
from coreman.runtime.worker.background import DEFAULT_TIMING, Timing
from coreman.runtime.worker.chat import queued_batch
from coreman.runtime.worker.chat.capacity import DEFERRALS_KEY, CapacityStage
from coreman.runtime.worker.chat.classify import ClassifyStage
from coreman.runtime.worker.chat.content import ContentStage
from coreman.runtime.worker.chat.converse import ConverseStage
from coreman.runtime.worker.chat.finalize import FinalizeStage
from coreman.runtime.worker.chat.intake import IntakeStage
from coreman.runtime.worker.chat.models import Intake, Prepared
from coreman.runtime.worker.chat.opening import OpenStage, ReboundPending, TurnCancelled
from coreman.runtime.worker.chat.session_switch import SessionSwitchStage
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.replies import reply_once

STOPPED = "这一轮还没开始就被停掉了"


def _with_steered(pre: Prepared, said: list[str]) -> Prepared:
    """做到一半时补的话接在提问后面，对话记录里才看得到。"""
    if not said or pre.content is None:
        return pre
    text = "\n\n".join([pre.content.text, *said])
    return replace(pre, content=replace(pre.content, text=text))


class ChatTaskHandler(
    IntakeStage,
    SessionSwitchStage,
    OpenStage,
    ContentStage,
    ConverseStage,
    ClassifyStage,
    CapacityStage,
    FinalizeStage,
):
    """主流水线。各阶段实现在同包模块里，这里组合它们并串起前置流程。"""

    kind = "chat"

    def __init__(self, *, timing: Timing = DEFAULT_TIMING) -> None:
        self.timing = timing
        self._on_first_event: Callable[[], None] | None = None  # 测试钩子

    # 驱动拒收（409）后重发的次数与间隔：会话属于别人时等它关掉（停后台任务最多半分钟）。
    LIVE_RETRIES = 8
    LIVE_RETRY_SECONDS = 5.0

    async def run(self, ctx: TaskContext) -> None:
        pre = await self._prepare(ctx)
        if pre is None:
            return
        # 和这一轮并行，不拖慢回复：管理员私聊时顺带提醒飞书应用缺的权限。
        offer = asyncio.create_task(self._offer_app_scopes(ctx, pre.intake))
        try:
            outcome = await self._converse(ctx, pre)
            for _ in range(self.LIVE_RETRIES):
                if outcome.live_conflict is None or ctx.cancel_event.is_set():
                    break
                try:
                    pre = await self._resend_live(ctx, pre, outcome.live_conflict)
                except TurnCancelled:
                    # 流已经开着：交给收尾，它按库里的取消原因写终态。
                    break
                outcome = await self._converse(ctx, pre)
            await self._finalize(ctx, _with_steered(pre, outcome.steered), outcome)
        finally:
            await offer

    async def _offer_app_scopes(self, ctx: TaskContext, intake: Intake) -> None:
        """员工的创建者在私聊里说话、它的飞书应用又缺权限：发一张补齐卡片。出错不影响这一轮。"""
        if (
            intake.bot.platform != "feishu"
            or intake.chat_type != "single"
            or ctx.task.payload.get("origin")
            or intake.speaker.user_id is None
        ):
            return
        from coreman.core.feishu_apps import scope_prompt

        try:
            async with ctx.session_factory() as session:
                if await scope_prompt.offer(
                    session,
                    ctx.cipher,
                    intake.bot,
                    intake.speaker.user_id,
                    intake.chat_id,
                    ctx.task.id,
                ):
                    await session.commit()
                    ctx.log.info("feishu_app_scopes_offered")
        except Exception as exc:  # noqa: BLE001 只是顺带提醒，失败记一笔就算了
            ctx.log.warning("feishu_app_scopes_offer_failed", **failure_fields(exc))

    async def _resend_live(self, ctx: TaskContext, pre: Prepared, code: str) -> Prepared:
        """驱动拒收后重建请求再发：流与对话记录沿用，还没有任何内容写出去。

        - `not_live`：要接进去的后台阶段刚好结束了，按普通一轮重建（照常签发凭据）。
        - `live_owner_mismatch`：会话还在别人的后台阶段里（多半正在关），等几秒再按当时的状态重建。
        - `live_busy`：另一条消息正接在这个进程上，等几秒再接（次数有上限）。
        """
        if code != "not_live":
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ctx.cancel_event.wait(), self.LIVE_RETRY_SECONDS)
        else:
            # 进程已经不在：那一段后台阶段交给它的观察任务收完（驱动的墓碑会补发结束帧），
            # 这一轮按新进程开，自己可能再进后台阶段。
            from coreman.core.chat import background_runs

            async with ctx.session_factory() as session:
                run = await background_runs.running_for(
                    session, pre.intake.bot.id, pre.intake.session_key, lock=True
                )
                if run is not None and run.relay_session_id == pre.info.relay_session_id:
                    await background_runs.replace(session, run)
                await session.commit()
        async with ctx.session_factory() as session:
            rebuilt = await self._open(
                session,
                ctx,
                pre.intake,
                pre.relay,
                pre.started_clock,
                reuse=pre,
                allow_join=code != "not_live",
            )
            await session.commit()
        ctx.log.info("live_resend", code=code, joined=rebuilt.request.live_join)
        return rebuilt

    # 群里别人的消息等后台结束：再认领时离放行时刻太近（或已过）也至少隔这么久再看。
    HOLD_MIN_SECONDS = 15.0

    async def _hold_for_background(self, ctx: TaskContext, intake: Intake) -> bool:
        """会话正在后台阶段、这一轮又不能写进那个进程：排队等它结束。返回 True 表示已处置。

        另起进程续同一个会话会让 CLI 把后台任务误判成已停、会话记录分叉；不带 owner 的请求又会
        被驱动拒收。所以会话有一段在跑时，这一轮要么写进去（本人、能接的轮次，判据与
        `_live_mode` 同一个 `_writes_into_live`），要么等：群里别人的消息等后台结束时放行
        （网关已发过选择卡片），主动插话直接让掉，正在关的几秒后再看。早该结束还没结束的，
        就地按到期收尾。
        """
        from coreman.core.chat import background_runs

        async with ctx.session_factory() as session:
            run = await background_runs.running_for(
                session, intake.bot.id, intake.session_key, lock=True
            )
            if run is None:
                return False
            now = datetime.now(UTC)
            if background_runs.overdue(run, now):
                # 到期 + 宽限都过了还挂着：看护进程没来得及收，这里收掉、放行排队的消息。
                await background_runs.conclude(session, run, "expired", f"hold:{ctx.task.id}")
                await session.commit()
                return False
            owner = (
                self._writes_into_live(ctx, intake)
                and intake.speaker.platform_user_id == run.owner_platform_user_id
            )
            if owner and run.close_requested_at is None:
                await session.commit()
                return False
            if ctx.task.payload.get("origin") == "observe":
                await tasks.finish(
                    session,
                    ctx.task.id,
                    status="cancelled",
                    error_code="observe_yielded",
                    only_active=True,
                )
                await session.commit()
                return True
            closing = run.close_requested_at is not None
            seconds = (
                self.LIVE_RETRY_SECONDS
                if closing
                else max(
                    (background_runs.hold_until(run) - now).total_seconds(),
                    self.HOLD_MIN_SECONDS,
                )
            )
            deferred = await tasks.defer(session, ctx.task.id, seconds=seconds)
            if deferred:
                current = await tasks.get(session, ctx.task.id)
                if current is not None:
                    current.payload = {
                        **current.payload,
                        **({} if closing else {"background_hold": str(run.id)}),
                        "background_waited": True,
                    }
            await session.commit()
        if not deferred:
            await self._cancelled_before_open(ctx)
        ctx.log.info("background_hold", run_id=run.id, closing=closing)
        return True

    async def _expire_topic_hold(self, ctx: TaskContext) -> None:
        from coreman.core.chat import topics

        async with ctx.session_factory() as session:
            current = await session.get(
                Task, ctx.task.id, populate_existing=True, with_for_update=True
            )
            if current is not None and ctx.task.session_key:
                await topics.choose(session, ctx.task.bot_id, ctx.task.session_key, fork=False)
                current.payload = {k: v for k, v in current.payload.items() if k != "topic_hold"}
            await session.commit()
        ctx.task.payload = {k: v for k, v in ctx.task.payload.items() if k != "topic_hold"}

    async def _prepare(self, ctx: TaskContext) -> Prepared | None:
        started = ctx.clock()
        if ctx.task.payload.get("topic_hold"):
            # 话题选择卡片到期没人选：按独立开启新会话处理，照常做这条。
            await self._expire_topic_hold(ctx)
        if ctx.task.payload.get("stale_hold"):
            # 等确认的消息又被认领，只可能是到期了还没人回：不做了，告诉发消息的人一句。
            async with ctx.session_factory() as session:
                await tasks.finish(
                    session, ctx.task.id, status="cancelled", error_code="stale_expired"
                )
                await queued_batch.tell_expired(session, ctx)
                await session.commit()
            return None
        async with ctx.session_factory() as session:
            current = await tasks.get(session, ctx.task.id)
            if current and current.cancel_requested_at:
                await tasks.finish(session, ctx.task.id, status="cancelled")
                await self._recover(session, ctx, None, STOPPED)
                await session.commit()
                return None
            resolved = await self._resolve(session, ctx)
            await session.commit()
        if resolved is None:
            return None
        intake, relay, parts = resolved
        if not ctx.solo_checked:
            # 续接、选项提交等自己拼 Intake 的入口：同样按这一刻的群成员判断一次。
            # 先提交再问飞书：`_resolve` 可能锁着续接记录，不能让它等网络。
            from coreman.runtime.worker.chat import solo

            is_solo = await solo.check(ctx, intake)
            async with ctx.session_factory() as session:
                intake = await solo.record(session, ctx, intake, is_solo)
                await session.commit()
        if is_assistant(intake.bot):
            from coreman.runtime.worker.chat import assistant_runtime

            # 个人助理只在能隔离运行的节点上跑：所在运行时不行就不派，私聊告诉所有者。
            if await assistant_runtime.paused(ctx, intake):
                return None
        # 当前席位的账号已知用完：先换运行时再开这一轮（全平台自动切换为「开」时才做）。
        if await self._capacity_before_turn(ctx, intake):
            return None
        # 等过后台阶段的消息不是被新消息替代：它本来就排在后面。
        waited = bool(ctx.task.payload.get("background_waited"))
        if ctx.task.attempts > 1 and not waited and await self._outdated(ctx, intake):
            return None
        if ctx.task.payload.get("origin") == "observe" and await self._observe_yields(ctx, intake):
            return None
        if queued_batch.is_plain(ctx.task):
            async with ctx.session_factory() as session:
                head, entries = await queued_batch.gather(session, ctx, intake)
                held = await queued_batch.hold_if_stale(session, ctx, intake, head, entries)
                await session.commit()
            if held:
                return None
            intake, parts = queued_batch.apply(intake, parts, entries)
        if await self._hold_for_background(ctx, intake):
            return None
        if not await self._take_session(ctx, intake):
            return None
        try:
            ready = await self._wait_superseded(ctx, intake.bot.id, intake.session_key)
        except TimeoutError:
            await self._session_busy(ctx, intake)
            return None
        if not ready:
            await self._cancelled_before_open(ctx)
            return None
        if is_assistant(intake.bot) and not await self._wait_transcript(ctx, intake):
            await self._cancelled_before_open(ctx)
            return None
        await self._read_group_cards(ctx, intake)
        ctx.knowledge_clue = await clues.find(
            ctx.session_factory, ctx.cipher, ctx.task, intake.bot, intake.text
        )
        if not await self._recheck_trigger(ctx, intake):
            await self._cancelled_before_open(ctx)
            return None
        await self._collect_attachments(ctx, intake)
        # 换到另一种底座之后的第一轮：开轮前先把接续摘要写好（没配摘要模型时什么都不做）。
        await self._prepare_handoff(ctx, intake)
        # 开轮时持有 bot 行锁：要等外面回话的（签发方、飞书）都在拿锁之前问好。
        from coreman.runtime.worker.chat import work

        await self._issue_ahead(ctx, intake, relay)
        await self._read_dispatch_staff(ctx, intake)
        await work.read_board(ctx, intake)
        if ctx.cancel_event.is_set():
            await self._cancelled_before_open(ctx)
            return None
        try:
            pre = await self._open_turn(ctx, intake, relay, started)
        except TurnCancelled as exc:
            # 等员工那一行的锁时被停或被替代，取消通知可能还没到：原因以库里的为准。
            ctx.cancel_reason = ctx.cancel_reason or exc.reason
            await self._cancelled_before_open(ctx)
            return None
        # 首帧必须等流建好并提交之后再写：flush 走的是另一个事务，看不见未提交的那一行。
        await pre.writer.flush(force=True)
        if self._needs_content():
            built = await self._build_content(ctx, pre, parts)
            if built is None:
                return None
            pre = replace(
                pre,
                content=built,
                request=replace(
                    pre.request,
                    user_content=self._user_content(built),
                ),
            )
        ctx.log.info("task_started", bot_key=intake.bot.bot_key, chat_type=intake.chat_type)
        return pre

    async def _open_turn(
        self, ctx: TaskContext, intake: Intake, relay: RelayServer, started: float
    ) -> Prepared:
        """开流。只改绑定之后这个会话的第一轮：原生记录还在上一个实例上时，开流的事务先回滚，
        不持锁把记录接过来，再开一次（重开时按接的结果办，见 `_settle_rebound`）。一轮最多重开
        一次；接手出任何错都按没接到算，这个会话退回文字续接。"""
        try:
            async with ctx.session_factory() as session:
                pre = await self._open(session, ctx, intake, relay, started)
                await session.commit()
        except ReboundPending as pending:
            from coreman.core.bots import rebind

            try:
                caught = await rebind.catch_up(
                    ctx.session_factory,
                    ctx.cipher,
                    bot_id=intake.bot.id,
                    relay_session_id=pending.relay_session_id,
                    origin=pending.origin,
                    target_relay_id=pending.relay_id,
                )
            except Exception:  # noqa: BLE001 接不过来只是退回文字续接，不能拦住这一轮
                ctx.log.warning("rebound_catch_up_failed", exc_info=True)
                caught = False
            ctx.log.info("rebound_catch_up", caught=caught)
            ctx.rebound_result = (
                pending.relay_session_id,
                pending.origin.relay_id,
                pending.relay_id,
                caught,
            )
        else:
            return pre
        finally:
            # 之后再开流（包括驱动拒收后的重发）不再为此重开：还接不上的直接退回文字续接。
            ctx.rebound_tried = True
        async with ctx.session_factory() as session:
            pre = await self._open(session, ctx, intake, relay, started)
            await session.commit()
        return pre

    async def _take_session(self, ctx: TaskContext, intake: Intake) -> bool:
        """开轮前占住会话：把同会话其它活动任务标成被替代。返回 False 表示这一轮不开了，
        任务已由这里处置。"""
        # supersede 必须先提交再等：被替代的任务跑在另一条连接上，看不见未提交的取消标记。
        async with ctx.session_factory() as session:
            await tasks.supersede(
                session, intake.bot.id, intake.session_key, except_task_id=ctx.task.id
            )
            await session.commit()
        return True

    async def _observe_yields(self, ctx: TaskContext, intake: Intake) -> bool:
        """插话回合从不替代别的回合：同一个群里已有别的回复在排队或在跑（多半是有人 @ 了它），
        就让给那一轮，自己不说了。"""
        async with ctx.session_factory() as session:
            others = [
                t
                for t in await tasks.open_for_session(
                    session, intake.bot.id, intake.session_key, "chat"
                )
                if t.id != ctx.task.id
            ]
            if others:
                await tasks.finish(
                    session,
                    ctx.task.id,
                    status="cancelled",
                    error_code="observe_yielded",
                    only_active=True,
                )
            await session.commit()
        return bool(others)

    async def _session_busy(self, ctx: TaskContext, intake: Intake) -> None:
        """上一轮迟迟停不下来：新消息不丢，放回队列稍后再认领；重排到头才告诉用户。

        等待期间还没开流、没碰会话，放回队列是干净的；再认领时照旧先等更早的任务退出，
        同会话串行不变。
        """
        # 为等额度、等换实例放回队列的那几次认领不算会话忙的重试。
        tries = ctx.task.attempts - int(ctx.task.payload.get(DEFERRALS_KEY) or 0)
        if tries < self.SUPERSEDE_MAX_ATTEMPTS:
            async with ctx.session_factory() as session:
                deferred = await tasks.defer(
                    session, ctx.task.id, seconds=self.SUPERSEDE_RETRY_SECONDS
                )
                await session.commit()
            if deferred:
                ctx.log.warning("session_busy_deferred", attempts=ctx.task.attempts)
                return
            # 没放回去：本任务刚被请求取消（stop / 更新的消息），按取消收尾。
            await self._cancelled_before_open(ctx)
            return
        ctx.log.warning("session_busy_gave_up", attempts=ctx.task.attempts)
        async with ctx.session_factory() as session:
            await reply_once(
                session,
                ctx,
                reply_context=intake.inbound.reply_context,
                text=msg("session_busy", ctx.locale),
            )
            owned = await tasks.finish(
                session, ctx.task.id, status="failed", error_code="session_busy", only_active=True
            )
            if owned:
                await self._recover(
                    session, ctx, "session_busy", "上一轮一直没停下来，这一轮没排上"
                )
            await session.commit()

    async def _outdated(self, ctx: TaskContext, intake: Intake) -> bool:
        """重排回来时同会话已有更新的消息：这一条已被它替代，不再作答（与运行中被替代同理）。"""
        async with ctx.session_factory() as session:
            newer = await tasks.has_newer(
                session,
                intake.bot.id,
                intake.session_key,
                task_id=ctx.task.id,
                kind=ctx.task.kind,
            )
            if newer:
                await tasks.finish(
                    session,
                    ctx.task.id,
                    status="cancelled",
                    error_code="superseded",
                    only_active=True,
                )
            await session.commit()
        if newer:
            ctx.log.info("deferred_task_superseded")
        return newer

    async def _cancelled_before_open(self, ctx: TaskContext) -> None:
        """还没开流就被取消：没有气泡要收尾，stop 的回执由命令自己发，只写终态。"""
        async with ctx.session_factory() as session:
            code, said = tasks.cancel_outcome(ctx.cancel_reason)
            owned = await tasks.finish(
                session,
                ctx.task.id,
                status="cancelled",
                error_code=code,
                error_message=said,
                bot_id=ctx.task.bot_id,
                only_active=True,
            )
            if owned:
                await self._recover(session, ctx, None, STOPPED)
            await session.commit()
        ctx.log.info("cancelled_before_open", reason=ctx.cancel_reason)

    async def _recover(
        self, session: AsyncSession, ctx: TaskContext, error_code: str | None, reason: str
    ) -> None:
        """任务会话的一轮还没开就结束了：任务不能停在「排队」没人管（见 `recover.lost`）。"""
        turn = await tasks.get(session, ctx.task.id)
        # 没人请求停、是这一轮自己不用开了（例如原消息撤回）：由撤回那边处理任务。
        if turn is None or (error_code is None and turn.cancel_requested_at is None):
            return
        await recover.lost(
            session,
            turn,
            error_code=error_code,
            reason=reason,
            now=datetime.now(UTC),
            base_url=ctx.public_base_url,
        )
