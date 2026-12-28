"""额度用完时自动换运行时在对话流水线里的两个触发点（全平台自动切换为「开」时才生效）。

- 开轮前（`_capacity_before_turn`）：当前席位的账号已知用完就不开这一轮，先换；换席位当场完成、
  这一轮照常开；换实例或哪儿都没余量时把这一轮放回队列，换好或额度恢复后再认领。
- 轮中撞限（`_continue_after_limit`）：这一轮的回复位置只写一行状态，换完后在同一个会话里
  另排一轮把原消息接着做完（载荷 `continue_after_limit` 记第几次）。
- 任务会话的一轮撞限（`_work_after_limit`）：任务已停在等额度（见 core/work_tasks/wakeups.py），
  这里试一次自动切换，换成了（或知道更早恢复）就把接着做的时间提前，由巡检排下一轮。

决定换不换、换到哪、等到什么时候都在 `core/bots/auto_switch_act.py`；这里只处理这一轮任务。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.bots import auto_switch_act, evacuate
from coreman.core.bus import outbox, tasks
from coreman.core.chat import liveness, sessions, tool_trace
from coreman.core.chat.rate_limit import RATE_LIMITED_CODE, countdown, strip_rate_limit_notice
from coreman.core.db.models import Bot, ChatLog
from coreman.core.i18n.messages import msg
from coreman.core.systems_catalog.context import carried
from coreman.core.timeutils import parse_ts
from coreman.runtime.worker.chat import queued_batch
from coreman.runtime.worker.chat.base import ChatStageBase
from coreman.runtime.worker.chat.models import Intake, Outcome, Prepared, Verdict
from coreman.runtime.worker.context import TaskContext

# 续跑任务的载荷：这是原消息因额度中断后的第几次续跑（定义在合并排队消息的模块里：续跑不参与合并）。
CONTINUE_KEY = queued_batch.CONTINUE_KEY
# 这条消息在开轮前已经引发过几次切换。
SWITCHES_KEY = "auto_switches"
# 这条消息从什么时候开始等（等换实例的作业或等额度，ISO 时间）：最长等 `auto_switch_act.WAIT_MAX`。
WAIT_SINCE_KEY = tasks.QUOTA_WAIT_KEY
# 这条消息已经被告知在等额度：每条消息只说一次。
WAIT_TOLD_KEY = "quota_wait_told"
# 这条消息已经被告知在等迁出节点的作业把员工搬走：每条消息只说一次。
EVACUATE_TOLD_KEY = "evacuate_wait_told"
# 这条消息为等额度、等换实例被放回队列过几次：每次再认领都会让 attempts 加一，会话忙时的重试
# 次数（`handler._session_busy`）要把这些扣掉。
DEFERRALS_KEY = "capacity_deferrals"
# 续跑一轮的本轮说明：原生会话带得过去时用；带不过去的首轮本来就附着原会话的对话。
CONTINUE_NOTE = "上一轮因额度中断，接着把刚才的请求做完，已经完成的步骤不要重做。"
# 续跑一轮带不过去原生会话时用：上一次做到一半，已经做过的写操作不要重复。
INTERRUPTED_NOTE = (
    "这条请求上一次处理到一半，因运行时额度用完被中断。有些步骤可能已经做过，包括写操作、"
    "已经发出的文件或消息。重复任何一步之前先确认它是否已经做过，做完的写操作不要重做。"
    "下面是中断之前已经回复给用户的内容（只取末尾部分）："
)
# 中断之前已回复的内容最多带这么多字（取末尾）。
INTERRUPTED_TEXT_CHARS = 2000
# 被打断的那一轮调用过的工具（对话记录上的工具轨迹）：接在后面，最多写最后这么多次。
INTERRUPTED_TRACE = "中断之前调用过的工具（按先后顺序，只有工具名与操作对象）："
INTERRUPTED_TRACE_CALLS = 20
# 续跑任务载荷里不带的键：这些描述原任务在队列里的位置（自己也会重新记）。
QUEUE_STATE_KEYS = (
    "busy_offer",
    "steerable",
    "interrupted_previous_task",
    "background_waited",
    # 排在别人的后台阶段后面（`background_hold` 是那次后台阶段，`background_offer` 是给这条
    # 发过「等它还是停掉」的卡）：续跑不在那个队里。
    "background_hold",
    "background_offer",
    "queued_migrating",
)
WAIT_EXPIRED_CODE = "quota_wait_expired"
# 旁听插话与调度是当下才有意义的轮次：换席位照做，但不为换实例或等额度把它们放回队列。
IMMEDIATE_ORIGINS = ("observe", "dispatch")
# 回复末尾那句「已改用〈模型〉」在送达之前取，最多等这么久（秒）。
NOTICE_TIMEOUT_SECONDS = 5
MODEL_LIMITED = "这个模型的额度用完了，改用 {} 马上接着做"


def waiting_text(
    ctx: TaskContext,
    platform: str,
    act: auto_switch_act.Act,
    now: datetime,
    *,
    timed: bool = False,
) -> str:
    """「都没余量」时告诉会话的那一句。同一次事件里说过了就只说还在等；`timed` 时只要知道恢复
    时间就说时间。"""
    if act.resume_at is None or not (act.first or timed):
        return msg("auto_switch_still_waiting", ctx.locale)
    if platform == "feishu":
        # 飞书卡片按看的人的时区显示时刻。
        return msg("auto_switch_waiting_at", ctx.locale, time=liveness.clock(act.resume_at, now))
    return msg(
        "auto_switch_waiting_in", ctx.locale, duration=countdown(act.resume_at, now, ctx.locale)
    )


class CapacityStage(ChatStageBase):
    """自动换运行时的两个触发点。"""

    async def _defer_for_capacity(
        self, ctx: TaskContext, seconds: float, patch: dict[str, Any]
    ) -> bool:
        """把这一轮放回队列并在载荷上记下状态；返回是否放回去了（被请求取消的放不回去）。"""
        async with ctx.session_factory() as session:
            deferred = await tasks.defer(session, ctx.task.id, seconds=seconds)
            if deferred:
                current = await tasks.get(session, ctx.task.id)
                if current is not None:
                    deferrals = int(current.payload.get(DEFERRALS_KEY) or 0) + 1
                    current.payload = {**current.payload, **patch, DEFERRALS_KEY: deferrals}
            await session.commit()
        return deferred

    async def _say_waiting(
        self, session: AsyncSession, ctx: TaskContext, intake: Intake, text: str
    ) -> None:
        """还没开流的一轮要等额度：单发一条说明（飞书引用原消息）。"""
        target: dict[str, Any] = {"chat_id": intake.chat_id}
        payload: dict[str, Any] = {"markdown": text}
        message_id = intake.inbound.reply_context.get("message_id")
        if intake.bot.platform == "feishu" and message_id:
            # 飞书引用回复读的是 text，不读 markdown。
            target["message_id"] = message_id
            payload = {"text": text, "_reply": True}
        await outbox.add(
            session,
            bot_id=intake.bot.id,
            platform=intake.bot.platform,
            kind="send",
            dedupe_key=f"task:{ctx.task.id}:quota_wait:{ctx.task.attempts}",
            target=target,
            payload=payload,
        )

    async def _capacity_before_turn(self, ctx: TaskContext, intake: Intake) -> bool:
        """开轮前：当前席位的账号已知用完就先换运行时。返回 True 表示这一轮先不开，任务已由这里
        处置（放回队列，或等太久按失败结束）。自动切换没开、账号有余量时返回 False。

        自动切换出错、超时，或者这一轮没能放回队列，也返回 False：照旧开这一轮（撞限就按原来的
        方式收尾），不会因为自动切换把这条消息弄丢。
        """
        from coreman.core.api_tasks.service import parse_client_session_key

        payload = ctx.task.payload
        if payload.get("api_client") or parse_client_session_key(intake.session_key) is not None:
            # 业务系统发起的任务（含人工协作、凭证、选择卡等续接轮）不触发整个员工自动换机。
            return False
        now = datetime.now(UTC)
        # 续跑任务不重新拿切换额度：已续跑的次数也算这条消息引发的切换。
        switches = max(int(payload.get(SWITCHES_KEY) or 0), int(payload.get(CONTINUE_KEY) or 0))
        act = await auto_switch_act.ensure_within(
            auto_switch_act.TURN_BUDGET_SECONDS,
            ctx.session_factory,
            ctx.settings_store,
            ctx.cipher,
            bot_id=intake.bot.id,
            trigger="pre_turn",
            now=now,
            session_key=intake.session_key,
            switches=switches,
        )
        if act.kind in ("off", "healthy"):
            return False
        if act.kind in ("seat", "rebound"):
            # 换了席位（实例没变），或只改了绑定（开轮时按员工此刻绑定的实例派发）：这一轮照常开；
            # 记下次数，防同一条消息换个不停。
            ctx.task.payload = {**payload, SWITCHES_KEY: switches + 1}
            try:
                async with ctx.session_factory() as session:
                    current = await tasks.get(session, ctx.task.id)
                    if current is not None:
                        current.payload = {**current.payload, SWITCHES_KEY: switches + 1}
                    await session.commit()
            except Exception:  # noqa: BLE001 次数没记上不影响这一轮
                ctx.log.warning("auto_switch_count_not_saved", exc_info=True)
            return False
        if payload.get("origin") in IMMEDIATE_ORIGINS:
            # 过后再说就不合时宜了：不排队等，这一轮照旧开（撞限就按原来的方式收尾）。
            return False
        if ctx.task.kind != "chat" or not queued_batch.is_plain(ctx.task):
            # 只有普通消息放回队列等：卡片提交、任务会话、确认后的续接、平台轮次在开轮之前
            # 已经推进了各自的状态，放回去再认领就接不上了；照旧开（撞限就按原来的方式收尾）。
            return False
        # 等换实例的作业和等额度共用一个起点（只记一次），一起算 `WAIT_MAX`。
        since = parse_ts(payload.get(WAIT_SINCE_KEY)) or now
        # 等的是平台的事：再认领时不按「等太久」问一次还要不要处理。
        patch: dict[str, Any] = {"queued_migrating": True, WAIT_SINCE_KEY: since.isoformat()}
        tell = False
        moving: str | None = None
        try:
            if now - since > auto_switch_act.WAIT_MAX:
                await self._wait_expired(ctx, intake)
                return True
            if act.kind == "relay":
                seconds = auto_switch_act.RELAY_WAIT_SECONDS
                patch[SWITCHES_KEY] = switches + (1 if act.started else 0)
                if not payload.get(EVACUATE_TOLD_KEY):
                    # 等的是管理员迁出节点时排的作业：它排在同一台节点别的员工后面，可能要等很久。
                    # 照旧排着等（节点上的目录操作一个一个做），告诉发消息的人一次。
                    async with ctx.session_factory() as session:
                        if await evacuate.queued_for(session, intake.bot.id):
                            moving = msg("auto_switch_waiting_evacuation", ctx.locale)
                            patch[EVACUATE_TOLD_KEY] = True
            else:
                assert act.resume_at is not None
                seconds = (act.resume_at - now).total_seconds()
                # 每条消息第一次放回去等额度时告诉发消息的人一次（先等过换实例的也一样）。
                tell = not payload.get(WAIT_TOLD_KEY)
                patch[WAIT_TOLD_KEY] = True
            deferred = await self._defer_for_capacity(ctx, seconds, patch)
        except Exception:  # noqa: BLE001 没放回去：任务还在手上，这一轮照旧开
            ctx.log.warning("auto_switch_before_turn_failed", exc_info=True)
            return False
        # 到这里任务已经不归这一轮了（放回了队列，或刚被请求取消）：后面出错只记日志。
        try:
            if not deferred:
                # 没放回去：这条刚被请求取消（stop / 被更新的消息替代），按取消收尾。
                async with ctx.session_factory() as session:
                    code, said = tasks.cancel_outcome(ctx.cancel_reason)
                    await tasks.finish(
                        session,
                        ctx.task.id,
                        status="cancelled",
                        error_code=code,
                        error_message=said,
                        bot_id=ctx.task.bot_id,
                        only_active=True,
                    )
                    await session.commit()
            elif moving is not None:
                async with ctx.session_factory() as session:
                    await self._say_waiting(session, ctx, intake, moving)
                    await session.commit()
            elif tell:
                # 再认领时载荷已记着说过，不重复。知道恢复时间就说时间：同一次事件里别的轮次
                # （旁听插话、超时没等到结论的一次）可能已经用掉了「第一次」，这条消息还没听过。
                async with ctx.session_factory() as session:
                    await self._say_waiting(
                        session, ctx, intake, waiting_text(ctx, "plain", act, now, timed=True)
                    )
                    await session.commit()
        except Exception:  # noqa: BLE001
            ctx.log.warning("auto_switch_before_turn_notice_failed", exc_info=True)
        ctx.log.info("auto_switch_before_turn", outcome=act.kind, deferred=deferred)
        return True

    async def _wait_expired(self, ctx: TaskContext, intake: Intake) -> None:
        """等额度等过了上限：这条不做了，告诉会话一声（不出声的轮次只结任务）。"""
        async with ctx.session_factory() as session:
            if queued_batch.is_plain(ctx.task):
                await self._say_waiting(
                    session, ctx, intake, msg("auto_switch_wait_expired", ctx.locale)
                )
            await tasks.finish(
                session,
                ctx.task.id,
                status="failed",
                error_code=WAIT_EXPIRED_CODE,
                only_active=True,
            )
            await session.commit()
        ctx.log.warning("auto_switch_wait_expired")

    async def _continue_after_limit(
        self, ctx: TaskContext, pre: Prepared, verdict: Verdict, out: Outcome
    ) -> Verdict | None:
        """这一轮撞了限：换运行时，并在同一个会话里另排一轮把原消息接着做完。

        返回改写过终稿的判定（只有一行状态，不附额度表、不发切换卡）；返回 None 表示不归自动
        切换管（没开、这位员工设为不换、不是普通的一条消息、沙箱里的轮次、已经续跑过三次），
        照旧走额度表与切换卡。自动切换出错、超时，或续跑没排上，同样返回 None：使用者拿到的
        至少和以前一样。
        任务此刻已经按失败结束，这里不再改它。
        """
        if (
            verdict.error_code != RATE_LIMITED_CODE
            # 个人助理在沙箱里的一轮：流里的额度告示可能是沙箱里的进程伪造的，不拿它当换的依据。
            or pre.request.sandbox
            or not queued_batch.is_plain(ctx.task)
        ):
            return None
        payload, now = ctx.task.payload, datetime.now(UTC)
        times = int(payload.get(CONTINUE_KEY) or 0)
        if times >= auto_switch_act.MAX_SWITCHES:
            # 一条消息最多自动续跑这么多次：之后照旧给告示、额度表和切换卡（不记录、不再换）。
            return None
        act = await auto_switch_act.ensure_within(
            auto_switch_act.TURN_BUDGET_SECONDS,
            ctx.session_factory,
            ctx.settings_store,
            ctx.cipher,
            bot_id=pre.intake.bot.id,
            trigger="limit_hit",
            now=now,
            session_key=pre.intake.session_key,
            switches=times,
            hit=True,
            hit_seat=out.runtime_seat_id,
            hit_relay_id=pre.relay.id,
        )
        if act.kind == "off":
            return None
        # 别人已经换好、重跑一次就行（healthy）最多一次：节点一直报告平台认为不在用的席位时，
        # 每次撞限都会得到 healthy。
        if act.kind == "healthy" and times >= 1:
            return None
        text = msg("auto_switch_continuing", ctx.locale)
        run_after: datetime | None = None
        since: datetime | None = None
        if act.kind == "relay":
            # 换实例的作业刚排上：稍等再认领；员工进入迁移后任务本来就不会被认领。
            run_after = now + timedelta(seconds=auto_switch_act.RELAY_WAIT_SECONDS)
        elif act.kind == "wait":
            since = parse_ts(payload.get(WAIT_SINCE_KEY)) or now
            if now - since > auto_switch_act.WAIT_MAX:
                ctx.log.warning("auto_switch_wait_expired")
                return replace(verdict, final_text=msg("auto_switch_wait_expired", ctx.locale))
            run_after = act.resume_at
            text = waiting_text(ctx, pre.intake.bot.platform, act, now)
        try:
            async with ctx.session_factory() as session:
                # 认领后并进这一轮的消息（`merged`、`busy_wait`）只记在库里：只从库里的这一行取
                # 这两项。库里其余后来写进去的（协作工具的计数等）只属于被打断的那一轮，不带走。
                row = await tasks.get(session, ctx.task.id)
                if row is not None:
                    await sealed.open_row(session, row)
                    payload = {
                        **payload,
                        **{
                            k: row.payload[k]
                            for k in (queued_batch.MERGED, "busy_wait")
                            if k in row.payload
                        },
                    }
                await tasks.enqueue(
                    session,
                    tasks.NewTask(
                        bot_id=ctx.task.bot_id,
                        kind="chat",
                        user_id=ctx.task.user_id,
                        session_key=ctx.task.session_key,
                        inbound_event_id=ctx.task.inbound_event_id,
                        dedupe_key=f"auto-continue:{ctx.task.id}",
                        run_after=run_after,
                        payload={
                            **carried(
                                payload,
                                WAIT_SINCE_KEY,
                                WAIT_TOLD_KEY,
                                EVACUATE_TOLD_KEY,
                                DEFERRALS_KEY,
                                SWITCHES_KEY,
                                *QUEUE_STATE_KEYS,
                            ),
                            CONTINUE_KEY: times + 1,
                            # 同一会话串行：排在这个会话已有的消息后面。
                            "serialize_session": True,
                            # 等的是平台的事，不再问「还要不要做」。
                            "stale_confirmed": True,
                            # 等额度的那一行状态已经说了在等：续跑开轮前再等也不再说。
                            **(
                                {WAIT_SINCE_KEY: since.isoformat(), WAIT_TOLD_KEY: True}
                                if since
                                else {}
                            ),
                        },
                    ),
                )
                await session.commit()
        except Exception:  # noqa: BLE001 续跑没排上：不能说「接着做」，照旧给额度表
            ctx.log.warning("auto_switch_continuation_not_queued", exc_info=True)
            return None
        ctx.log.info("auto_switch_after_limit", outcome=act.kind, times=times + 1)
        return replace(verdict, final_text=text)

    async def _work_after_limit(self, ctx: TaskContext, pre: Prepared, out: Outcome) -> None:
        """任务会话的一轮撞了限：任务已按额度停下、等到重置时间由巡检接着做。先试自动切换，
        换了席位或实例（或别处更早恢复）就把时间提前。出错、超时只记日志：任务照样到点接着做。

        这一轮用的不是员工配置的模型、账号又没用完：多半只是这个模型自己的限额，改用员工配置的模型
        接着做，不给整个员工换运行时（撞限本身就算换的依据，会带走他别的会话）。"""
        from coreman.core.work_tasks import wakeups
        from coreman.runtime.worker.chat.work import code_of

        code = code_of(pre.intake.session_key)
        if code is None or pre.request.sandbox:
            return
        now = datetime.now(UTC)
        if await self._model_limited(ctx, pre, code, now):
            return
        act = await auto_switch_act.ensure_within(
            auto_switch_act.TURN_BUDGET_SECONDS,
            ctx.session_factory,
            ctx.settings_store,
            ctx.cipher,
            bot_id=pre.intake.bot.id,
            trigger="limit_hit",
            now=now,
            session_key=pre.intake.session_key,
            switches=0,
            hit=True,
            hit_seat=out.runtime_seat_id,
            hit_relay_id=pre.relay.id,
        )
        if act.kind == "off" or (act.kind == "wait" and act.resume_at is None):
            return
        at = (
            act.resume_at
            if act.kind == "wait" and act.resume_at is not None
            else now + timedelta(seconds=auto_switch_act.RELAY_WAIT_SECONDS)
            if act.kind == "relay"
            else now
        )
        try:
            async with ctx.session_factory() as session:
                await wakeups.quota_switched(session, code, act.kind, at, now)
                await session.commit()
        except Exception:  # noqa: BLE001 提前不了也没关系：任务照样到重置时间接着做
            ctx.log.warning("work_quota_switch_failed", exc_info=True)
        ctx.log.info("work_after_limit", outcome=act.kind)

    async def _model_limited(
        self, ctx: TaskContext, pre: Prepared, code: str, now: datetime
    ) -> bool:
        """单个模型的限额：任务改用员工配置的模型、马上接着做。返回处理了没有。"""
        from coreman.core.work_tasks import tiers, wakeups

        if pre.request.model == pre.intake.bot.model:
            return False
        try:
            async with ctx.session_factory() as session:
                if await auto_switch_act.account_spent(session, pre.relay.id, now):
                    return False
                bot = await session.get(Bot, pre.intake.bot.id)
                if bot is None or not await tiers.drop_model(session, code, bot):
                    return False
                await wakeups.quota_switched(
                    session, code, "model", now, now, said=MODEL_LIMITED.format(bot.model)
                )
                await session.commit()
        except Exception:  # noqa: BLE001 没改成就按撞限照旧处理
            ctx.log.warning("work_model_limit_failed", exc_info=True)
            return False
        ctx.log.info("work_model_limited", model=pre.request.model, now_uses=bot.model)
        return True

    async def _switch_notice(self, ctx: TaskContext, pre: Prepared, verdict: Verdict) -> Verdict:
        """被自动换了模型之后的第一条成功回复：末尾加一句换成了哪个模型，每个会话只说一次。
        取不到（出错、超时）就不加，回复照常送达。"""
        if not pre.info.switch_notice or verdict.log_status not in ("success", "ask_user"):
            return verdict

        async def take() -> str | None:
            async with ctx.session_factory() as session:
                model = await sessions.take_switch_notice(
                    session, bot_id=pre.intake.bot.id, session_key=pre.intake.session_key
                )
                await session.commit()
            return model

        try:
            model = await asyncio.wait_for(take(), timeout=NOTICE_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 只是多说一句，不能耽误这条回复
            ctx.log.warning("auto_switch_notice_failed", exc_info=True)
            return verdict
        if not model or model != pre.request.model:
            # 记下之后员工又换了模型（比如管理员手动换过）：这句话已经不对了，取走不说。
            return verdict
        note = "\n\n" + msg("auto_switch_model_changed", ctx.locale, model=model)
        done = msg("done_suffix", ctx.locale)
        text = verdict.final_text
        if text.endswith(done):
            # 「✅ 回复已生成」继续压尾。
            return replace(verdict, final_text=text[: -len(done)] + note + done)
        return replace(verdict, final_text=text + note)

    async def _interrupted_note(self, ctx: TaskContext) -> str:
        """续跑一轮带不过去原生会话：告诉模型上一次做到一半，并附上中断前已回复给用户的内容
        （最后 `INTERRUPTED_TEXT_CHARS` 字）。读日志出错就只给说明，不能因此耽误这一轮。"""
        origin = str(ctx.task.dedupe_key or "").removeprefix("auto-continue:")
        try:
            async with ctx.session_factory() as session:
                row = await session.scalar(
                    select(ChatLog)
                    .where(ChatLog.task_id == int(origin), ChatLog.bot_id == ctx.task.bot_id)
                    .order_by(ChatLog.id.desc())
                    .limit(1)
                )
                # 个人助理的正文是封存的：显式还原，读不出来的当作没有。
                if row is not None:
                    await sealed.open_rows(session, [row])
        except Exception:  # noqa: BLE001 只是补充信息
            ctx.log.warning("auto_switch_interrupted_text_failed", exc_info=True)
            return INTERRUPTED_NOTE
        text = row.response_content if row is not None else None
        partial = strip_rate_limit_notice(text or "").strip()
        note = INTERRUPTED_NOTE
        if partial:
            note = f"{note}\n{partial[-INTERRUPTED_TEXT_CHARS:]}"
        # 个人助理不记轨迹；旧版本写的记录上也没有：这时说明和以前一字不差。
        calls = tool_trace.render(
            row.tool_trace if row is not None else None, last=INTERRUPTED_TRACE_CALLS
        )
        return f"{note}\n{INTERRUPTED_TRACE}{calls}" if calls else note
