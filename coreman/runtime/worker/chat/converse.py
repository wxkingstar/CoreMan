"""消费阶段：逐帧消费 SSE、驱动两阶段超时，结果只记进 Outcome。"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import AsyncIterator
from typing import Any

from coreman.core.bus import outbox
from coreman.core.chat import dispatch, group_observe, liveness, quiet_notice, tool_trace
from coreman.core.db import outage
from coreman.core.db.models import Task
from coreman.core.i18n.messages import msg
from coreman.core.logging import failure_fields
from coreman.core.relay.client import LiveConflictError
from coreman.core.relay.sse import (
    ActualModelEvent,
    AskUserQuestionEvent,
    BackgroundEvent,
    BackgroundTasksEvent,
    FinishEvent,
    ImageDelta,
    LiveJoinedEvent,
    McpStatusEvent,
    PlanUpdate,
    RateLimitEvent,
    RelayErrorEvent,
    RuntimeObservationEvent,
    SseEvent,
    SteeredEvent,
    TextDelta,
    ThinkingDelta,
    ToolUseStart,
    UsageEvent,
)
from coreman.runtime.worker.chat import reply_files
from coreman.runtime.worker.chat.base import ChatStageBase
from coreman.runtime.worker.chat.models import Outcome, Prepared
from coreman.runtime.worker.chat.reply_images import ReplyImages
from coreman.runtime.worker.chat.steering import Steering
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.mcp_status import log_mcp_status


async def _guard_state(ctx: TaskContext) -> tuple[bool, str | None, bool, bool] | None:
    """协作轮次每秒核对一次任务行：（已请求取消, 取消原因, 已交接, 已封顶）；行没了返回 None。"""
    async with ctx.session_factory() as session:
        task = await session.get(Task, ctx.task.id)
        if task is None:
            return None
        return (
            task.cancel_requested_at is not None,
            task.cancel_reason,
            bool(task.payload.get("collaboration_handoff")),
            bool(task.payload.get("collaboration_budget")),
        )


async def next_event(gen: AsyncIterator[SseEvent]) -> SseEvent | None:
    """取下一个事件，流结束返回 None。

    包一层是为了让它成为一个普通协程：调用方要把它塞进 `asyncio.Task` 才能跨越「静默
    超时」继续活着，而 `StopAsyncIteration` 穿过 Task 边界的行为并不友好。
    """
    try:
        return await anext(gen)
    except StopAsyncIteration:
        return None


def _clip(text: str, limit: int = 60) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


class ConverseStage(ChatStageBase):
    """消费 SSE。"""

    async def _converse(self, ctx: TaskContext, pre: Prepared) -> Outcome:
        out = Outcome(request_started=ctx.clock())
        client = ctx.relay_client_factory(pre.relay)
        # 显式关闭生成器才能断开连接，让 relay 停止当前 CLI。
        gen = client.chat_stream(
            pre.request, total_timeout=float(pre.intake.bot.sse_timeout_seconds)
        )
        supervisor = pre.supervisor
        images = ReplyImages(pre.intake.bot, ctx.cipher)
        steering = Steering(ctx, pre, client)
        stopping = asyncio.ensure_future(ctx.cancel_event.wait())
        pending: asyncio.Task[SseEvent | None] | None = None
        silent_since = ctx.clock()
        guard_checked = silent_since - 1
        # 飞书个人工具叠加在普通助手上，不受协作轮次的工具预算与逐秒复核约束。
        guarded = bool(
            pre.request.env_vars.get("COREMAN_COLLABORATION_TOKEN")
            or ctx.task.payload.get("collaboration_id")
            or ctx.task.payload.get("human_collaboration_id")
        )
        # 工具数封顶只针对机器人之间的协作（可能互相求助成环）：帮忙/续接轮次一开始就封顶；
        # 发起方要等本轮真的调用过协作工具（任务上记了协作计数）才封顶，只是挂着入口的
        # 长任务（群里有别的 AI 员工）不受限。
        capped = bool(ctx.task.payload.get("collaboration_id"))
        observe = ctx.task.payload.get("origin") == "observe"
        dispatching = ctx.task.payload.get("origin") == dispatch.ORIGIN
        try:
            await steering.start()
            while True:
                if ctx.cancel_event.is_set():
                    out.cancelled, out.reason = True, ctx.cancel_reason
                    return out
                if pending is None:
                    pending = asyncio.ensure_future(next_event(gen))
                # 1 秒一跳：超时判定不能依赖「下一帧什么时候来」，沉默的流也要按点切后台。
                done, _ = await asyncio.wait(
                    {pending, stopping},
                    timeout=self.TICK_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                now = ctx.clock()
                if guarded and now - guard_checked >= 1:
                    guard_checked = now
                    guard = await outage.retry(
                        functools.partial(_guard_state, ctx), what="collaboration_guard"
                    )
                    cancelled, reason, handoff, budget = guard or (True, "reaper", False, False)
                    if cancelled:
                        out.cancelled, out.reason = True, reason
                        return out
                    if handoff:
                        out.collaboration_handoff = True
                        return out
                    capped = capped or budget
                if dispatching and now - (out.request_started or now) >= dispatch.LIMIT_SECONDS:
                    out.cancelled, out.reason = True, "dispatch_timeout"
                    return out
                if observe:
                    elapsed = now - (out.request_started or now)
                    if elapsed >= group_observe.INTERJECT_LIMIT_SECONDS:
                        out.cancelled, out.reason = True, "observe_timeout"
                        return out
                    if not out.observe_acked and elapsed >= group_observe.INTERJECT_ACK_SECONDS:
                        await self._observe_ack(ctx, pre)
                        out.observe_acked = True
                if await supervisor.tick(now) == "expired":
                    # 硬 TTL：返回即可，finally 会断连（=让 relay 杀掉这一轮 CLI）。
                    out.cancelled, out.reason = True, "hard_ttl"
                    return out
                if pending in done:
                    event, pending = pending.result(), None
                    if event is None:
                        return out
                    silent_since = now
                    self._apply(ctx, pre, out, event)
                    if isinstance(event, SteeredEvent) and (
                        said := await steering.read(event.steer_id)
                    ):
                        out.steered.append(said)
                        pre.writer.set_thinking_line(
                            msg("steered_line", ctx.locale, text=_clip(said))
                        )
                    if isinstance(event, ImageDelta):
                        out.text_events += 1
                        writer = pre.writer
                        writer.add_text(await images.markdown(event, writer.pending_text))
                    await pre.writer.flush()
                    if capped and out.tool_events >= 64:
                        out.cancelled, out.reason = True, "collaboration_budget_exhausted"
                        return out
                elif not done and now - silent_since >= self.SILENT_WARN_SECONDS:
                    # 静默只提醒、不中断：工具跑十几分钟不吐字是正常的，中断才是事故。
                    ctx.log.warning("sse_silent", seconds=int(now - silent_since))
                    silent_since = now
                    quiet = pre.writer.quiet_seconds()
                    if (
                        not out.quiet_noticed
                        and quiet >= liveness.QUIET_NOTIFY_SECONDS
                        and quiet_notice.applies_to(ctx.task)
                    ):
                        out.quiet_noticed = True
                        await self._quiet_notice(ctx, pre, int(quiet // 60))
                    if pre.writer.check_stuck():
                        # 命令行很久没有任何事件、又不在已知长等待里：卡片标「疑似卡住」，先不中断。
                        ctx.log.warning("cli_suspected_stuck")
                        await pre.writer.flush(force=True)
                    elif pre.writer.stuck_too_long():
                        # 标了疑似卡住之后仍然一直没有动静：自动停掉，告诉人停在哪、为什么。
                        ctx.log.warning("cli_stuck_stopped")
                        out.cancelled, out.reason = True, "stuck_timeout"
                        return out
                if not done:
                    # 被节流挡下的最后一段：接着跑一条长命令时，好一会儿没有下一帧来带它。
                    await pre.writer.flush()
                await supervisor.on_progress(now, pre.writer.pending_text, pre.writer.boundaries)
                if out.ask_user:
                    return out
        except LiveConflictError as exc:
            # 驱动拒收、还没开始执行：交给处理器调整后重发（见 handler.run）。
            ctx.log.info("live_conflict", code=exc.code)
            out.live_conflict = exc.code
            out.error = exc
            return out
        except Exception as exc:  # noqa: BLE001 任何异常都只算这一轮失败，统一进 _classify
            ctx.log.warning("task_failed", **failure_fields(exc))
            out.error = exc
            return out
        finally:
            stopping.cancel()
            await steering.close()
            if pending is not None:
                # 先把还在等下一帧的那个 Task 停掉，生成器才关得动；关掉 = 断开 = 让 relay 停任务。
                pending.cancel()
                await asyncio.wait({pending})
            await gen.aclose()
            await client.aclose()
            await images.aclose()

    def _apply_background(
        self,
        ctx: TaskContext,
        pre: Prepared,
        out: Outcome,
        event: BackgroundTasksEvent | BackgroundEvent | LiveJoinedEvent,
    ) -> None:
        """后台任务的帧：快照记进 Outcome，卡片区块的数据随 activity 写库。"""
        from coreman.core.chat import background_runs

        tasks_ = ctx.redact_json(list(event.tasks))
        writer = pre.writer
        if isinstance(event, LiveJoinedEvent):
            out.live_joined, out.live_join_tasks = True, list(tasks_)
            writer.set_thinking_line(
                msg("live_joined_line", ctx.locale, n=len(background_runs.running(tasks_)))
            )
        elif isinstance(event, BackgroundEvent):
            out.background, out.background_deadline = True, event.deadline
        out.background_tasks = background_runs.merge(out.background_tasks, tasks_)
        if not out.live_joined:
            # 本人接着发的那一轮不画区块：区块在开工那一轮的卡片上，由观察任务更新。
            writer.set_background({"tasks": out.background_tasks})

    async def _observe_ack(self, ctx: TaskContext, pre: Prepared) -> None:
        """插话回合跑久了：引用触发消息回一句「我看一下」，让大家知道有人在处理。"""
        message_id = pre.intake.inbound.reply_context.get("message_id")
        if pre.intake.bot.platform != "feishu" or not message_id:
            return

        async def write() -> None:
            async with ctx.session_factory() as session:
                await outbox.add(
                    session,
                    bot_id=pre.intake.bot.id,
                    platform="feishu",
                    kind="send",
                    dedupe_key=f"{ctx.task.id}:observe_ack",
                    target={"chat_id": pre.intake.chat_id, "message_id": message_id},
                    payload={"text": msg("observe_ack", ctx.locale), "_reply": True},
                )
                await session.commit()

        # 带去重键：库短暂不可用时等它恢复再排，不会回两句。
        await outage.retry(write, what="observe_ack")

    async def _quiet_notice(self, ctx: TaskContext, pre: Prepared, minutes: int) -> None:
        """很久没有新动作：引用提问那条消息发一张卡，说停在哪一步，让他选继续等还是停下。"""
        bot, message_id = pre.intake.bot, pre.intake.inbound.reply_context.get("message_id")
        target: dict[str, Any] = {"chat_id": pre.intake.chat_id}
        reply = bot.platform == "feishu" and bool(message_id)
        if reply:
            target["message_id"] = message_id

        async def write() -> None:
            async with ctx.session_factory() as session:
                waiting = await quiet_notice.waiting_behind(session, ctx.task)
                card = quiet_notice.notice_card(
                    bot.platform,
                    ctx.task.id,
                    minutes=minutes,
                    step=pre.writer.step or str(pre.writer.activity.get("label") or ""),
                    waiting=len(waiting),
                    locale=ctx.locale,
                )
                await outbox.add(
                    session,
                    bot_id=bot.id,
                    platform=bot.platform,
                    kind="send",
                    dedupe_key=f"{ctx.task.id}:quiet_notice",
                    target=target,
                    payload={"card": card, **({"_reply": True} if reply else {})},
                )
                await session.commit()

        # 带去重键：库短暂不可用时等它恢复再排，换进程接手也不会发两张。
        await outage.retry(write, what="quiet_notice")
        ctx.log.info("quiet_notice_sent", minutes=minutes)

    def _apply(self, ctx: TaskContext, pre: Prepared, out: Outcome, event: SseEvent) -> None:
        if isinstance(event, BackgroundTasksEvent | BackgroundEvent | LiveJoinedEvent):
            self._apply_background(ctx, pre, out, event)
            return
        if isinstance(event, RuntimeObservationEvent):
            out.runtime_seat_id = event.seat_id
            out.state_mirrored = event.state_mirror
            return
        if isinstance(event, McpStatusEvent):
            log_mcp_status(ctx.log, event)
            return
        if isinstance(event, SteeredEvent):
            return  # 要写库，由消费循环处理
        if isinstance(event, ActualModelEvent):
            out.actual_model = event.model
            return
        if not out.saw_event:
            # 单独记一个「见过帧」的标志：`counted` 不数 FinishEvent，用它判首帧会重复触发。
            out.saw_event = True
            from coreman.core.observability.metrics import FIRST_BYTE

            if out.request_started is not None:
                FIRST_BYTE.labels(str(pre.relay.id)).observe(
                    max(0, ctx.clock() - out.request_started)
                )
            ctx.log.info("first_event", event_type=type(event).__name__)
            if self._on_first_event is not None:
                self._on_first_event()
        writer = pre.writer
        if isinstance(event, TextDelta):
            out.text_events += 1
            writer.add_text(event.text)
        elif isinstance(event, ThinkingDelta):
            out.thinking_events += 1
            writer.add_thinking(event.text)
        elif isinstance(event, ToolUseStart):
            out.tool_events += 1
            out.tools.append(event.name)
            tool_trace.add(
                out.tool_trace,
                name=event.name,
                target=event.target,
                summary=event.summary,
                redact=ctx.redact,
                at=(ctx.clock() - out.request_started if out.request_started is not None else None),
            )
            reply_files.touched(out.file_paths, event.name, event.target)
            writer.add_tool(event.name, event.summary, event.command, background=event.background)
        elif isinstance(event, PlanUpdate):
            writer.set_plan(event.items)
        elif isinstance(event, RelayErrorEvent):
            out.relay_error = True
            out.relay_error_text += event.text
            out.relay_error_code = event.code or out.relay_error_code
            writer.add_text(event.text)
        elif isinstance(event, UsageEvent):
            out.usage_events += 1
            out.usage = event
        elif isinstance(event, RateLimitEvent):
            out.rate_limits = {**event.data, "seat_id": out.runtime_seat_id}
        elif isinstance(event, AskUserQuestionEvent):
            out.ask_user, out.questions = True, list(event.questions)
        elif isinstance(event, FinishEvent):
            out.finish_reason = event.reason
