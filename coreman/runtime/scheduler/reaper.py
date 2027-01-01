"""看护动作：掉线任务收尸 + 过期行清理。

每个动作都是一条独立的函数：接收 `session` 与 `now`、返回处理条数、**不 commit**——事务边界
交给调用方（主循环一个动作一个短事务，用例则直接在自己的会话里断言）。`now` 由调用方传进来
而不是各自取 `now()`：一轮看护里的所有判定必须用同一个时间基准，否则「先判租约过期、后判实例
死亡」会在秒边界上互相打架，用例也没法稳定复现。

这里是唯一直接对总线表做批量 DML 的地方（`coreman/runtime/bus` 的函数管单行语义）：收尸与
GC 天然是集合操作，一条 `delete/update ... RETURNING` 比「查出来再逐行调 bus」便宜一个数量级；
带业务语义的那部分（任务落 failed、流补终态、出站入队）仍然走 bus，通知才不会漏发。
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from sqlalchemy import and_, delete, exists, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql import Executable

from coreman.core.api_tasks import uploads as api_task_uploads
from coreman.core.api_tasks.service import CLIENT_SESSION_PREFIX
from coreman.core.api_tasks.service import SILENT_KEY as API_SILENT_KEY
from coreman.core.assistants import access_log, sealed
from coreman.core.assistants.kinds import BOT_HELP_KIND, SILENT_KINDS
from coreman.core.bots import evacuate
from coreman.core.bots.auto_switch import DISPATCHER_ORIGIN, EVACUATE_ORIGIN
from coreman.core.bots.workspace_transfer import release_fence
from coreman.core.bus import leases, outbox, streams, tasks
from coreman.core.bus.notify import notify
from coreman.core.bus.tasks import ACTIVE
from coreman.core.chat import chat_logs, group_observe, interactions, liveness, solo_group
from coreman.core.chat.chat_logs import ChatLogEntry, ChatLogWriter
from coreman.core.config import get_settings
from coreman.core.db import outage
from coreman.core.db.models import (
    CHAT_LOG_RUNNING,
    CHAT_TYPES,
    AutoSwitchEvent,
    Bot,
    BotLease,
    ChatLog,
    ChatSession,
    FeishuSentMessage,
    GroupObserveDecision,
    InboundEvent,
    InteractionState,
    OutboxItem,
    ProcessInstance,
    RuntimeAccountReading,
    Task,
    TaskStream,
    WorkTaskSignal,
)
from coreman.core.feishu_docs import consent as doc_consents
from coreman.core.i18n.messages import msg
from coreman.core.kb import tools as kb_tools
from coreman.core.knowledge.installation import recover_installations
from coreman.core.logging import get_logger
from coreman.core.personal_credentials import service as credential_requests
from coreman.core.settings_schema import SETTING_DEFAULTS
from coreman.core.settings_store import SettingsStore
from coreman.core.systems_catalog import batch as systems_batch
from coreman.core.systems_catalog import confirm as systems_confirm
from coreman.core.systems_catalog import lost_click
from coreman.core.work_tasks import recover

# worker 每 10 秒写一次任务心跳，60 秒一次都没写上来就当这个 worker 没了。
TASK_TIMEOUT_SECONDS = 60
# 网关租约的过期判据与网关自己抢占时用的完全同源，否则会出现「谁都不认为对方死了」的僵局。
LEASE_STALE_SECONDS = leases.STALE_AFTER_SECONDS
INSTANCE_DEAD_SECONDS = 60
INSTANCE_PURGE_DAYS = 7
STREAM_RETENTION_HOURS = 1
OUTBOX_RETENTION_DAYS = 7
# 保留期：终态任务与入站事件留 90 天（审计看 chat_logs，不靠这两张表），机器人发出的飞书消息
# 正文（供引用回读）同样 90 天；失败 / 跳过的出站条目留 30 天给人排查。
TASK_RETENTION_DAYS = 90
INBOUND_RETENTION_DAYS = 90
OUTBOX_FAILED_RETENTION_DAYS = 30
# 群聊旁听的判断记录带群消息摘录，只为复核留一个月。
OBSERVE_DECISION_RETENTION_DAYS = 30
# 任务平台的叫醒、判断、没人管记录：只供看报告。
WORK_TASK_SIGNAL_RETENTION_DAYS = 30
AUTO_SWITCH_EVENT_RETENTION_DAYS = 90
# 运行时账号额度的历史读数：估容量只看最近 7 天，多留几周给回头核对用。
ACCOUNT_READING_RETENTION_DAYS = 35
# 保留期清理分批删：每批一个短事务，一轮最多这么多批——积压几十万行时也不会长时间持锁。
RETENTION_BATCH = 1000
RETENTION_MAX_BATCHES = 20
TERMINAL_TASK_STATUSES = ("succeeded", "failed", "cancelled", "timed_out")
LOST_ERROR_CODE = tasks.LOST_ERROR_CODE
LOST_ERROR_MESSAGE = "worker 心跳超时"
# 任务结束这么久了对话记录还在进行中，才由巡检按任务终态结掉（见 close_abandoned_turns）。
ABANDONED_TURN_GRACE_SECONDS = 120
TASK_TO_LOG_STATUS = {"succeeded": "success", "cancelled": "stopped", "timed_out": "timeout"}

log = get_logger(__name__)

Job = Callable[[AsyncSession, datetime], Awaitable[int]]


async def _affected(session: AsyncSession, stmt: Executable) -> int:
    """跑一条带 RETURNING 的批量 DML，返回命中条数。

    `synchronize_session=False`：这些行要么马上没了，要么调用方会用 `populate_existing`
    取回，让 ORM 再去补一次同步查询纯属浪费。
    """
    rows = (await session.execute(stmt, execution_options={"synchronize_session": False})).all()
    return len(rows)


# ---- 收尸 -----------------------------------------------------------------


async def reap_lost_tasks(
    session: AsyncSession,
    now: datetime,
    *,
    timeout_seconds: int = TASK_TIMEOUT_SECONDS,
    chat_logs_factory: async_sessionmaker[AsyncSession] | None = None,
    base_url: str = "",
) -> int:
    """worker 掉线（进程被杀、机器宕、网络割裂）后替它把手里的任务收尾。

    任务会话里的一轮，任务本身也要接着安排（见 `work_tasks.recover`），不然停在「进行中」没人管。
    另外三件事缺一不可，少一件用户那边就是永远转圈：① 任务落 `failed/worker_lost`；② 流补一个
    终态，网关据此把最后一段推出去；③ 推不动流的（proactive、或 finish 已经推过）改走出站箱，
    `dedupe_key` 保证同一个任务反复收尸也只会发出去一条。

    `claimed` 同样要收：worker 认领之后、`start` 之前被杀（或 `start` 就没写成），这一行
    再也不会有人动它——只看 `running` 的话它会一直挂在在途列表里，用户那边永远转圈。
    """
    # 一批里是各个机器人的任务：一条解不开的不能让整批回滚、每轮都卡在同一行。
    sealed.tolerate_undecryptable(session)
    cutoff = now - timedelta(seconds=timeout_seconds)
    # claimed 行可能还没写过 heartbeat_at，用认领时刻兜底。
    beat = func.coalesce(Task.heartbeat_at, Task.claimed_at)
    stmt = (
        select(Task)
        .where(Task.status.in_(ACTIVE), beat < cutoff)
        .order_by(Task.id)
        .limit(500)
        .with_for_update(skip_locked=True)
    )
    lost = list(
        (await session.execute(stmt, execution_options={"populate_existing": True})).scalars()
    )
    # 个人助理的载荷是密文：后面要从里面取会话与消息信息写记录、通知用户。
    await sealed.open_rows(session, lost)
    writer = None if chat_logs_factory is None else ChatLogWriter(chat_logs_factory)
    for task in lost:
        bot = await session.get(Bot, task.bot_id)
        stream = await streams.get(session, task.id)
        # 日志先攒好：finish 之后 task 的属性会被过期掉，再读要多打一次 SELECT。
        # 定时执行的记录由 cron 看护按执行记录收尾，这里不碰。
        # 管理台发起的切换作业也不是对话轮次。
        turn = task.kind not in {
            "cron_run",
            credential_requests.DELIVER_KIND,
            "escalation_media",
            "skill_install",
            "systems_batch_run",
        } and not (
            task.kind == "relay_switch"
            # 平台自己排的切换、迁出节点排的、调度员替人排的同样不是对话轮次：不补对话记录，
            # 也不往聊天里发「进程没了」。
            and (task.payload or {}).get("origin")
            in ("admin", "auto", EVACUATE_ORIGIN, DISPATCHER_ORIGIN)
        )
        chat_id = await _real_chat_id(session, task)
        entry = _lost_entry(task, stream, bot, now, chat_id) if turn else None
        task_id = task.id
        # 同上：finish 之后再读要多打一次 SELECT。
        payload, started_at = dict(task.payload or {}), task.started_at
        said: str | None = None
        await tasks.finish(
            session,
            task.id,
            status="failed",
            error_code=LOST_ERROR_CODE,
            error_message=LOST_ERROR_MESSAGE,
            bot_id=task.bot_id,
        )
        if task.kind == "relay_switch":
            # 切换作业断了：绑定只在最后一个事务里改，员工仍在原运行时上，解除迁移隔离。
            await release_fence(
                session,
                task.bot_id,
                "切换中断，原绑定已保留，请重试",
                # 断掉的是会做预同步的作业（管理台发起的、迁出节点的、调度员代切的）才换掉
                # 预同步的进度。
                presync=(task.payload or {}).get("origin")
                in ("admin", EVACUATE_ORIGIN, DISPATCHER_ORIGIN),
            )
            if bot is not None:
                # 迁出节点、调度员代切、节点断了排的作业也记一条结论：一次迁出的记录条数等于排上的
                # 作业数；调度员的确认卡上那一行也据此更新。
                await evacuate.closed_early(
                    session,
                    bot,
                    payload,
                    error=evacuate.REAPED,
                    skipped=False,
                    now=now,
                    started_at=started_at,
                )
        if task.kind == "choice_submit":
            try:
                state_id = uuid.UUID(str(task.payload.get("state_id")))
            except (ValueError, TypeError):
                pass
            else:
                await session.execute(
                    delete(InteractionState).where(
                        InteractionState.id == state_id, InteractionState.status == "submitted"
                    )
                )
        if task.kind == "card_action":
            # 正在按确认卡执行时没了：把每一项做到哪一步告诉用户和模型，不能只叫他再点一次。
            said = await _lost_click(session, task, payload)
        if task.kind == credential_requests.DELIVER_KIND:
            # 直接投递密钥时没了：不再重投，按「结果未知」或「没有提交」更新卡片、告诉用户或续接。
            await credential_requests.lost_delivery(session, task_id, payload)
        try:
            async with session.begin_nested():
                await recover.lost(
                    session,
                    task,
                    error_code=LOST_ERROR_CODE,
                    reason="平台重启或出错，这一轮中断了",
                    now=now,
                    base_url=base_url,
                )
        except Exception as exc:
            if outage.deadlocked(exc) or outage.unavailable(exc):
                raise
            # 一件任务收不好不能让整批回滚：总线上照样结掉，任务由巡检兜底。
            log.exception("lost_turn_not_recovered", task_id=task_id)
        await _tell_user(session, task, stream, bot, chat_id, said)
        if entry is None:
            continue
        # 开过流的轮次已有进行中的记录：同一事务里按失联结掉，保留开流时写下的内容。
        closed = await chat_logs.close_running(
            session,
            task_id,
            status="timeout",
            error_code=LOST_ERROR_CODE,
            error_message=LOST_ERROR_MESSAGE,
            bot_id=task.bot_id,
        )
        if not closed and writer is not None:
            await writer.write(entry)
    return len(lost)


async def recover_terminal_streams(session: AsyncSession, now: datetime) -> int:
    """补偿任务终态提交后、流终态提交前崩溃的窗口；不重跑模型或改变任务结果。"""
    sealed.tolerate_undecryptable(session)
    rows = list(
        await session.execute(
            select(Task, TaskStream)
            .join(TaskStream, TaskStream.task_id == Task.id)
            .where(
                Task.status.in_(("succeeded", "failed", "cancelled", "timed_out")),
                Task.finished_at < now - timedelta(seconds=60),
                TaskStream.is_complete.is_(False),
            )
            .order_by(Task.id)
            .limit(500)
            .with_for_update(skip_locked=True)
        )
    )
    for task, stream in rows:
        # 个人助理的载荷与半截正文是密文：还原后再拼终稿（读不出来就走兜底文案）。
        await sealed.open_rows(session, [task, stream])
        final = stream.final_text or stream.pending_text or msg("stream_recovered")
        activity = None
        if stream.reply_context.get("_observe"):
            # 旁听、调度回合写到一半的是给平台看的原始输出，没有定稿就一个字也不发到群里。
            final = stream.final_text or group_observe.NO_REPLY
        elif task.status != "succeeded":
            final += "\n\n" + msg("stream_interrupted")
            activity = liveness.interrupted_activity(stream.activity, liveness.REASON_RECOVERED)
        await streams.complete(
            session, task.id, final_text=final, activity=activity, bot_id=task.bot_id
        )
        # 不出声的流（`_silent`，个人助理的子任务）不往会话里补发：结局由对账带回主会话。
        if stream.reply_context.get("_silent") or final == group_observe.NO_REPLY:
            continue
        if stream.delivery_mode != "stream" or stream.finish_pushed_at is not None:
            bot = await session.get(Bot, task.bot_id)
            chat_id = stream.reply_context.get("chat_id") or _chat_id(task)
            if bot and chat_id:
                await outbox.add(
                    session,
                    bot_id=bot.id,
                    platform=bot.platform,
                    kind="send",
                    dedupe_key=f"{task.id}:terminal-recovery",
                    target={"chat_id": str(chat_id)},
                    payload={"markdown": final},
                )
    return len(rows)


async def close_abandoned_turns(session: AsyncSession, now: datetime) -> int:
    """兜底：任务已经结束（或已被删掉）的轮次，对话记录还停在进行中，按任务终态结掉。

    正常收尾与收尸都在抢终态的同一事务里结掉记录，走到这里的只有漏网的：删机器人级联删掉了
    在途任务、升级窗口里旧版本的看护收了尸等。等 `ABANDONED_TURN_GRACE_SECONDS` 再动手，
    cron 看护这类按自己口径收尾的路径先走完。
    """
    sealed.tolerate_undecryptable(session)
    cutoff = now - timedelta(seconds=ABANDONED_TURN_GRACE_SECONDS)
    rows = (
        await session.execute(
            select(
                ChatLog.id,
                ChatLog.bot_id,
                Task.id,
                Task.status,
                Task.error_code,
                Task.error_message,
            )
            .outerjoin(Task, Task.id == ChatLog.task_id)
            .where(
                ChatLog.status == CHAT_LOG_RUNNING,
                or_(
                    and_(Task.id.is_(None), ChatLog.request_at < cutoff),
                    and_(Task.status.in_(TERMINAL_TASK_STATUSES), Task.finished_at < cutoff),
                ),
            )
            .order_by(ChatLog.id)
            .limit(500)
            .with_for_update(of=ChatLog, skip_locked=True)
        )
    ).all()
    for log_id, bot_id, task_id, task_status, error_code, error_message in rows:
        code: str | None
        message: str | None
        if task_status is None:
            status, code, message = "error", "task_missing", "任务记录已不存在（如机器人已删除）"
        else:
            status = TASK_TO_LOG_STATUS.get(task_status, "error")
            # 这里只取了任务的一列：先还原成明文，再按对话记录这一列重新封存（两列的 AAD 不同）。
            plain = await sealed.open_value(
                session, Task, "error_message", bot_id, error_message, row_id=task_id
            )
            code, message = error_code, plain[:5000] if plain else None
        stored = await sealed.seal_values(session, ChatLog, bot_id, {"error_message": message})
        await session.execute(
            update(ChatLog)
            .where(ChatLog.id == log_id)
            .values(
                status=status,
                error_code=code,
                error_message=stored["error_message"],
                latency_ms=chat_logs.elapsed_ms(),
            )
        )
    if rows:
        # 正常路径不该走到这里：数量持续不为零说明有收尾路径漏写了记录。
        log.warning("abandoned_turns_closed", count=len(rows))
    return len(rows)


async def _lost_click(session: AsyncSession, task: Task, payload: dict[str, Any]) -> str | None:
    """收口一次丢了的卡片点击；返回该对用户说的话（`messages` 的键），None 照普通失联说。"""
    try:
        async with session.begin_nested():
            return await lost_click.settle(session, get_settings().build_cipher(), task, payload)
    except Exception as exc:
        if outage.deadlocked(exc) or outage.unavailable(exc):
            raise
        # 一张卡收不好不能让整批回滚；做到哪不清楚，就不能叫用户重试。
        log.exception("lost_click_not_settled", task_id=task.id)
        return systems_confirm.LOST_UNKNOWN


async def _tell_user(
    session: AsyncSession,
    task: Task,
    stream: TaskStream | None,
    bot: Bot | None,
    chat_id: str,
    said: str | None = None,
) -> None:
    """把「进程没了」告诉用户：能补流就补流，补不了就主动发一条。

    Args:
        said: 点确认卡执行到一半的，按做到哪说（`_lost_click`），不说「请重试」
    """
    # 只有还在推的流式回复才能靠 finish 送达；proactive 与 finish 已推的流，网关不会再碰它。
    pushable = (
        stream is not None
        and not stream.is_complete
        and stream.delivery_mode == "stream"
        and stream.finish_pushed_at is None
    )
    # 推得出去就把已经写了一半的正文带上，用户至少看得到中断前的内容。
    body = stream.pending_text if stream is not None and pushable else ""
    if task.kind == "chat":
        # 对话轮次：流上写过正文或记过动作，说明运行时这一轮开始过，会话里记着做到了哪，回复
        # 「继续」接得上；认领了还没开始的没有产出，请对方重发。
        lost = liveness.interrupt_closing(
            "interrupt_worker_lost",
            resumable=stream is not None
            and bool(stream.pending_text or (stream.activity or {}).get("at")),
            kept="interrupt_kept_above" if body else None,
        )
    else:
        # 命令、点卡片这些不是对话轮次，没有「继续」可言：重试就是再发一次、再点一次。
        lost = msg(said or LOST_ERROR_CODE)
    if stream is not None and not stream.is_complete:
        prefix = f"{body}\n\n" if body else ""
        await streams.complete(
            session,
            task.id,
            final_text=prefix + lost,
            activity=liveness.interrupted_activity(stream.activity, liveness.REASON_WORKER_LOST),
            bot_id=task.bot_id,
        )
    # 不出声的任务类型没有人在等这一轮，它的会话键也不一定是一个能发消息的会话；静默执行的
    # 业务系统任务结果只经查询接口返回，同样不往私聊发。
    if pushable or task.kind in SILENT_KINDS or (task.payload or {}).get(API_SILENT_KEY):
        return
    if not chat_id:
        return
    await outbox.add(
        session,
        bot_id=task.bot_id,
        platform=bot.platform if bot is not None else str(_message(task).get("platform") or ""),
        kind="send",
        dedupe_key=f"{task.id}:send:lost",
        target={"chat_id": chat_id},
        payload={"markdown": lost},
    )


def _message(task: Task) -> dict[str, Any]:
    payload: dict[str, Any] = task.payload or {}
    message = payload.get("message")
    return message if isinstance(message, dict) else {}


def _chat_id(task: Task) -> str:
    return str(_message(task).get("chat_id") or task.session_key or "")


async def _real_chat_id(session: AsyncSession, task: Task) -> str:
    """任务实际所在的会话。业务系统代人发起的任务用自己的独立会话键（`api:<编号>`），不是能发
    消息的会话，真正的会话记在它的入站事件上。"""
    chat_id = _chat_id(task)
    if chat_id.startswith(CLIENT_SESSION_PREFIX) and task.inbound_event_id is not None:
        found = await session.scalar(
            select(InboundEvent.chat_id).where(InboundEvent.id == task.inbound_event_id)
        )
        return found or chat_id
    return chat_id


def _lost_entry(
    task: Task, stream: TaskStream | None, bot: Bot | None, now: datetime, chat_id: str
) -> ChatLogEntry:
    """收尸也要留一条 `timeout` 日志：管理台的失败率统计不能因为进程没了就少算一笔。"""
    payload: dict[str, Any] = task.payload or {}
    message = _message(task)
    chat_type = str(message.get("chat_type") or "single")
    request_at = task.claimed_at or task.run_after
    # 个人助理调度来的一轮：不是所有者发来的私聊，不能据此记「他私聊过这位员工」；记录与正常
    # 收尾的一样标为私有、类型用任务类型，管理者只看得到发生过这一轮。
    dispatched = task.kind == BOT_HELP_KIND
    return ChatLogEntry(
        bot_id=task.bot_id,
        bot_key=str(bot.bot_key if bot is not None else payload.get("bot_key") or ""),
        platform=str(bot.platform if bot is not None else message.get("platform") or ""),
        chat_type=chat_type if chat_type in CHAT_TYPES else "single",
        message_type=BOT_HELP_KIND if dispatched else "text",
        status="timeout",
        request_at=request_at,
        user_id=task.user_id,
        platform_user_id=_text_or_none(payload.get("platform_user_id")),
        chat_id=chat_id or None,
        session_key=task.session_key or _text_or_none(message.get("session_key")),
        model=bot.model if bot is not None else None,
        stream_id=stream.stream_id if stream is not None else None,
        task_id=task.id,
        error_code=LOST_ERROR_CODE,
        error_message=LOST_ERROR_MESSAGE,
        latency_ms=int((now - request_at).total_seconds() * 1000),
        private=dispatched or solo_group.kept_private(task),
        # 一律不算触达：带着 user_id 的任务都是平台建的（任务平台开工、API、各种续接），不是这个
        # 人刚发来的私聊消息；载荷里也多半没有那条消息，会话号是拿会话键兜底的，可能只是占位
        # （`work:<任务编号>`），不是一个能推送的会话。
        reach=False,
    )


def _text_or_none(value: Any) -> str | None:
    return None if value is None else str(value)


# ---- 过期清理 --------------------------------------------------------------


async def release_stale_leases(session: AsyncSession, now: datetime) -> int:
    """持有者心跳过期的租约就地释放，并按 bot 发 `lease_changed`。

    网关自己抢占时也会绕过过期的持有者，这里多做一步是为了让**别的**网关立刻被叫醒，而不是
    等到它下一轮兜底扫描；顺带把 `connection_state` 落成 disconnected，管理台不再显示假在线。
    """
    cutoff = now - timedelta(seconds=LEASE_STALE_SECONDS)
    stmt = (
        update(BotLease)
        .where(BotLease.holder_instance.is_not(None), BotLease.heartbeat_at < cutoff)
        .values(holder_instance=None, released_at=now, connection_state="disconnected")
        .returning(BotLease.bot_id)
    )
    rows = (await session.execute(stmt, execution_options={"synchronize_session": False})).all()
    for row in rows:
        await notify(session, "lease_changed", {"bot_id": str(row[0])})
    return len(rows)


async def mark_dead_instances(session: AsyncSession, now: datetime) -> int:
    """心跳断了 60 秒的实例标记为已停止：进程被 kill -9 时没人来写 stopped_at。"""
    cutoff = now - timedelta(seconds=INSTANCE_DEAD_SECONDS)
    stmt = (
        update(ProcessInstance)
        .where(ProcessInstance.stopped_at.is_(None), ProcessInstance.heartbeat_at < cutoff)
        .values(stopped_at=now)
        .returning(ProcessInstance.id)
    )
    return await _affected(session, stmt)


async def purge_instances(session: AsyncSession, now: datetime) -> int:
    """停掉超过 7 天的实例行删掉（外键都是 SET NULL，删它不会带走任务与租约）。"""
    cutoff = now - timedelta(days=INSTANCE_PURGE_DAYS)
    stmt = (
        delete(ProcessInstance)
        .where(ProcessInstance.stopped_at.is_not(None), ProcessInstance.stopped_at < cutoff)
        .returning(ProcessInstance.id)
    )
    return await _affected(session, stmt)


async def cleanup_streams(session: AsyncSession, now: datetime) -> int:
    """完成 1 小时以上的流删掉：网关掉线补推的窗口早过了，留着只是拖慢活跃流的扫描。"""
    cutoff = now - timedelta(hours=STREAM_RETENTION_HOURS)
    stmt = (
        delete(TaskStream)
        .where(TaskStream.is_complete.is_(True), TaskStream.completed_at < cutoff)
        .returning(TaskStream.task_id)
    )
    return await _affected(session, stmt)


async def cleanup_outbox(
    session: AsyncSession, now: datetime, *, limit: int = RETENTION_BATCH
) -> int:
    """出站条目按保留期删一批：发出去的留 7 天，失败 / 跳过的留 30 天（那是要人来看的）。"""
    sent_cutoff = now - timedelta(days=OUTBOX_RETENTION_DAYS)
    failed_cutoff = now - timedelta(days=OUTBOX_FAILED_RETENTION_DAYS)
    doomed = (
        select(OutboxItem.id)
        .where(
            or_(
                and_(OutboxItem.status == "sent", OutboxItem.sent_at < sent_cutoff),
                and_(
                    OutboxItem.status.in_(("failed", "skipped")),
                    OutboxItem.created_at < failed_cutoff,
                ),
            )
        )
        .order_by(OutboxItem.id)
        .limit(limit)
        .correlate(None)
    )
    stmt = delete(OutboxItem).where(OutboxItem.id.in_(doomed)).returning(OutboxItem.id)
    return await _affected(session, stmt)


async def cleanup_tasks(
    session: AsyncSession, now: datetime, *, limit: int = RETENTION_BATCH
) -> int:
    """终态超过保留期的任务删一批（流与飞书投递状态随外键级联删掉）。"""
    cutoff = now - timedelta(days=TASK_RETENTION_DAYS)
    doomed = (
        select(Task.id)
        .where(Task.finished_at < cutoff, Task.status.in_(TERMINAL_TASK_STATUSES))
        .order_by(Task.finished_at)
        .limit(limit)
        .correlate(None)
    )
    stmt = delete(Task).where(Task.id.in_(doomed)).returning(Task.id)
    return await _affected(session, stmt)


async def cleanup_inbound_events(
    session: AsyncSession, now: datetime, *, limit: int = RETENTION_BATCH
) -> int:
    """超过保留期的入站事件删一批；还有任务引用的先留着（任务按自己的保留期走完再删）。"""
    cutoff = now - timedelta(days=INBOUND_RETENTION_DAYS)
    referenced = exists().where(Task.inbound_event_id == InboundEvent.id)
    doomed = (
        select(InboundEvent.id)
        .where(InboundEvent.received_at < cutoff, ~referenced)
        .order_by(InboundEvent.id)
        .limit(limit)
        .correlate(None)
    )
    stmt = delete(InboundEvent).where(InboundEvent.id.in_(doomed)).returning(InboundEvent.id)
    return await _affected(session, stmt)


async def cleanup_feishu_sent(
    session: AsyncSession, now: datetime, *, limit: int = RETENTION_BATCH
) -> int:
    """超过保留期的飞书发出消息正文删一批：再老的消息被引用就走飞书接口现读。"""
    cutoff = now - timedelta(days=INBOUND_RETENTION_DAYS)
    doomed = (
        select(FeishuSentMessage.bot_id, FeishuSentMessage.message_id)
        .where(FeishuSentMessage.created_at < cutoff)
        .order_by(FeishuSentMessage.created_at)
        .limit(limit)
        .correlate(None)
    )
    stmt = (
        delete(FeishuSentMessage)
        .where(tuple_(FeishuSentMessage.bot_id, FeishuSentMessage.message_id).in_(doomed))
        .returning(FeishuSentMessage.message_id)
    )
    return await _affected(session, stmt)


async def recover_outbox_attempts(session: AsyncSession, now: datetime) -> int:
    """网关在等回执时丢下的出站尝试放回队列（结果未知按普通失败退避重发）。"""
    return await outbox.recover_abandoned(session)


async def cleanup_sessions(session: AsyncSession, now: datetime, ttl_hours: int) -> int:
    """超过 TTL 没说过话的会话映射删掉，下次再聊就是一轮全新的 relay 会话。"""
    cutoff = now - timedelta(hours=ttl_hours)
    stmt = (
        delete(ChatSession)
        .where(ChatSession.last_active_at < cutoff)
        .returning(ChatSession.session_key)
    )
    return await _affected(session, stmt)


# ---- 编排 -----------------------------------------------------------------


def _job_name(job: Job) -> str:
    target = job.func if isinstance(job, partial) else job
    return f"{getattr(target, '__module__', '?')}.{getattr(target, '__qualname__', repr(target))}"


async def _run(factory: async_sessionmaker[AsyncSession], job: Job, now: datetime) -> int:
    """一个动作一个短事务：某一项卡住或报错，不能把同一轮里的其它项一起拖下水。

    出错的那一项回滚、记一条日志、按处理 0 条算，下一轮照常再试；同一轮里后面的项不受影响。
    """
    try:
        async with factory() as session:
            affected = await job(session, now)
            await session.commit()
            return affected
    except Exception:  # noqa: BLE001 一条处理不了的数据只能耽误它自己这一项
        log.exception("scheduler_job_failed", job=_job_name(job))
        return 0


async def run_tick(
    factory: async_sessionmaker[AsyncSession],
    now: datetime,
    *,
    chat_logs_factory: async_sessionmaker[AsyncSession] | None = None,
    reap_lost: bool = True,
    base_url: str = "",
) -> dict[str, int]:
    """高频那一档：收尸、放掉死网关的租约、标记死实例——都是「有人在等」的事。

    Args:
        reap_lost: 这一轮判不判 worker 失联（看护刚拿到看护权时先不判，见 scheduler 主循环）
        base_url: 平台的公开地址，写进任务卡片的链接
    """
    reap: Job = partial(reap_lost_tasks, chat_logs_factory=chat_logs_factory, base_url=base_url)
    return {
        "lost_tasks": await _run(factory, reap, now) if reap_lost else 0,
        "terminal_streams_recovered": await _run(factory, recover_terminal_streams, now),
        "skill_installations_recovered": await _run(factory, recover_installations, now),
        "stale_leases": await _run(factory, release_stale_leases, now),
        "dead_instances": await _run(factory, mark_dead_instances, now),
        "outbox_attempts_recovered": await _run(factory, recover_outbox_attempts, now),
        # 写操作确认卡被飞书拒收：告诉提问人没有执行，并作废那一批。
        "confirm_cards_undelivered": await _run(factory, systems_confirm.undelivered, now),
        # 批量写操作执行到一半、执行任务没了（worker 掉线）：接着排下一段。
        "systems_batches_revived": await _run(factory, systems_batch.revive, now),
    }


async def run_cleanup(
    factory: async_sessionmaker[AsyncSession], store: SettingsStore, now: datetime
) -> dict[str, int]:
    """低频那一档：纯 GC，晚做一分钟没人会察觉。"""
    ttl = int(await store.get("session_ttl_hours", SETTING_DEFAULTS["session_ttl_hours"]))
    sessions: Job = partial(cleanup_sessions, ttl_hours=ttl)
    return {
        "old_streams": await _run(factory, cleanup_streams, now),
        "old_sessions": await _run(factory, sessions, now),
        "purged_instances": await _run(factory, purge_instances, now),
        # 待答状态到点置 expired。读路径（get_open）本来就按 expires_at 过滤，不靠这一步才正确；
        # 但卡片回调是按 task_id 前缀反查的，那条路没有时间条件，得靠 status 认出「这轮已经过期」。
        # 确认卡：过期的改成可以重新发起，过了保留期（第一次发卡后 24 小时）的连同暂存内容清掉。
        "confirm_cards_swept": await _run(factory, systems_confirm.sweep, now),
        "interactions_expired": await _run(factory, interactions.expire_due, now),
        "credential_requests_expired": await _run(factory, credential_requests.expire_due, now),
        "doc_consents_expired": await _run(factory, doc_consents.expire_due, now),
        # 一次性交付的值正常由续接轮收尾时擦掉；处理器崩溃、任务没被认领就结束的，这里补擦。
        "credential_handoffs_wiped": await _run(factory, credential_requests.wipe_handoffs, now),
        "abandoned_turns": await _run(factory, close_abandoned_turns, now),
        # 业务系统上传的图片：没被任务用上的 24 小时、被用上的 30 天后连同内容删掉。
        "api_task_uploads_swept": await _run(factory, api_task_uploads.sweep, now),
    }


async def cleanup_observe_decisions(
    session: AsyncSession, now: datetime, *, limit: int = RETENTION_BATCH
) -> int:
    cutoff = now - timedelta(days=OBSERVE_DECISION_RETENTION_DAYS)
    doomed = (
        select(GroupObserveDecision.id)
        .where(GroupObserveDecision.created_at < cutoff)
        .order_by(GroupObserveDecision.id)
        .limit(limit)
        .correlate(None)
    )
    stmt = (
        delete(GroupObserveDecision)
        .where(GroupObserveDecision.id.in_(doomed))
        .returning(GroupObserveDecision.id)
    )
    return await _affected(session, stmt)


async def cleanup_work_task_signals(
    session: AsyncSession, now: datetime, *, limit: int = RETENTION_BATCH
) -> int:
    cutoff = now - timedelta(days=WORK_TASK_SIGNAL_RETENTION_DAYS)
    doomed = (
        select(WorkTaskSignal.id)
        .where(WorkTaskSignal.handled_at < cutoff)
        .order_by(WorkTaskSignal.id)
        .limit(limit)
        .correlate(None)
    )
    stmt = delete(WorkTaskSignal).where(WorkTaskSignal.id.in_(doomed)).returning(WorkTaskSignal.id)
    return await _affected(session, stmt)


async def cleanup_auto_switch_events(
    session: AsyncSession, now: datetime, *, limit: int = RETENTION_BATCH
) -> int:
    cutoff = now - timedelta(days=AUTO_SWITCH_EVENT_RETENTION_DAYS)
    doomed = (
        select(AutoSwitchEvent.id)
        .where(AutoSwitchEvent.created_at < cutoff)
        .order_by(AutoSwitchEvent.id)
        .limit(limit)
        .correlate(None)
    )
    stmt = (
        delete(AutoSwitchEvent).where(AutoSwitchEvent.id.in_(doomed)).returning(AutoSwitchEvent.id)
    )
    return await _affected(session, stmt)


async def cleanup_account_readings(
    session: AsyncSession, now: datetime, *, limit: int = RETENTION_BATCH
) -> int:
    cutoff = now - timedelta(days=ACCOUNT_READING_RETENTION_DAYS)
    doomed = (
        select(RuntimeAccountReading.id)
        .where(RuntimeAccountReading.observed_at < cutoff)
        .order_by(RuntimeAccountReading.id)
        .limit(limit)
        .correlate(None)
    )
    stmt = (
        delete(RuntimeAccountReading)
        .where(RuntimeAccountReading.id.in_(doomed))
        .returning(RuntimeAccountReading.id)
    )
    return await _affected(session, stmt)


async def run_retention(
    factory: async_sessionmaker[AsyncSession],
    now: datetime,
    *,
    batch: int = RETENTION_BATCH,
    max_batches: int = RETENTION_MAX_BATCHES,
) -> dict[str, int]:
    """保留期那一档（小时级）：分批删过期的任务、入站事件与出站条目，每批一个短事务。

    顺序不能换：任务引用入站事件，先删任务，入站事件才删得掉。
    """
    jobs: dict[str, Callable[..., Awaitable[int]]] = {
        "old_tasks": cleanup_tasks,
        "old_inbound_events": cleanup_inbound_events,
        "old_outbox": cleanup_outbox,
        "old_feishu_sent": cleanup_feishu_sent,
        "old_observe_decisions": cleanup_observe_decisions,
        "old_work_task_signals": cleanup_work_task_signals,
        "old_auto_switch_events": cleanup_auto_switch_events,
        "old_account_readings": cleanup_account_readings,
        "old_credential_requests": credential_requests.cleanup,
        "old_doc_consents": doc_consents.cleanup,
        "old_knowledge_queries": kb_tools.cleanup,
        # 个人助理的访问记录留 180 天。
        "old_assistant_access_log": access_log.cleanup,
    }
    counts: dict[str, int] = {}
    for key, job in jobs.items():
        step: Job = partial(job, limit=batch)
        total = 0
        for _ in range(max_batches):
            deleted = await _run(factory, step, now)
            total += deleted
            if deleted < batch:
                break
        counts[key] = total
    return counts
