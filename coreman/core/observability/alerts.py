"""事务化告警边沿，只有 scheduler leader 评估，通知复用持久出站箱。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox, tasks
from coreman.core.chat import liveness
from coreman.core.db.models import (
    AlertState,
    AppLease,
    AutoSwitchEvent,
    Bot,
    BotLease,
    OutboxItem,
    PlatformApp,
    RelayServer,
    RuntimeNode,
    Setting,
    Task,
    User,
    UserIdentity,
    WecomBotProvision,
)
from coreman.core.i18n.messages import msg

# 自动换运行时的告警按这么久之内的记录判断。
AUTO_SWITCH_WINDOW = timedelta(minutes=30)
# 排队等了这么久才算滞留。
QUEUE_WAIT = timedelta(seconds=300)
# 前面那条任务这么久没有输出，才算把对话挡住了：与卡片上标「疑似卡住」同一个时长。
SILENT = timedelta(seconds=liveness.STUCK_SECONDS)
# 运行时异常持续这么久才通知：偶发的一次调用失败，下一次成功就恢复了。
RELAY_HOLDOFF_MINUTES = 10
# 正文带参数的告警，恢复时用另一句：触发那一刻的参数不落库。
_RECOVERED_TEXT = {
    "alert_queue_blocked": "alert_queue_blocked_recovered",
    "alert_queue_held": "alert_queue_held_recovered",
    "alert_release_switch": "alert_release_switch_recovered",
}


def alert_text(
    row: AlertState, locale: str, *, recovered: bool, params: Mapping[str, object] | None = None
) -> str:
    title = msg("alert_recovered" if recovered else "alert_firing", locale)
    if recovered and row.message_key == "alert_relay":
        # 没有参数：实例已停用、删除或改成私有，不是查到它恢复了。
        body = msg(
            "alert_relay_recovered" if params else "alert_relay_gone", locale, **params or {}
        )
    elif recovered and row.message_key in _RECOVERED_TEXT:
        # 按任务报的告警，键的最后一段就是任务号。
        body = msg(_RECOVERED_TEXT[row.message_key], locale, task=row.key.rsplit(":", 1)[-1])
    else:
        body = msg(row.message_key, locale, **(params or {}))
    return f"{title}\n{body}"


async def emit(
    session: AsyncSession,
    row: AlertState,
    *,
    recovered: bool,
    params: Mapping[str, object] | None = None,
) -> None:
    setting = await session.get(Setting, "alert_channels")
    channels = setting.value.get("channels", []) if setting else []
    for channel in channels:
        app = await session.get(PlatformApp, uuid.UUID(channel["platform_app_id"]))
        user = await session.get(User, uuid.UUID(channel["user_id"]))
        if not app or not app.enabled or "notify" not in app.capabilities or not user:
            continue
        if (
            user.status != "active"
            or user.source == "bootstrap"
            or user.role not in {"platform_admin", "ai_committee"}
        ):
            continue
        identity = await session.scalar(
            select(UserIdentity).where(
                UserIdentity.user_id == user.id, UserIdentity.platform == app.platform
            )
        )
        if not identity:
            continue
        phase = "recovered" if recovered else "firing"
        content = alert_text(row, user.locale or "zh", recovered=recovered, params=params)
        await outbox.add(
            session,
            bot_id=None,
            platform=app.platform,
            kind="notify",
            dedupe_key=f"alert:{row.key}:{row.generation}:{phase}:{app.id}:{user.id}",
            target={
                "platform_app_id": str(app.id),
                "user_id": str(user.id),
                "platform_user_id": identity.platform_user_id,
                "alert_key": row.key,
                "alert_generation": row.generation,
                "alert_recovered": recovered,
            },
            payload={"content": content, "msgtype": "text"},
        )


async def observe(
    session: AsyncSession,
    key: str,
    active: bool,
    message_key: str,
    now: datetime,
    *,
    delay: int = 0,
    params: Mapping[str, object] | None = None,
) -> bool:
    row = await session.get(AlertState, key, with_for_update=True)
    if row is None:
        row = AlertState(
            key=key,
            active=False,
            firing=False,
            generation=0,
            updated_at=now,
            message_key=message_key,
        )
        session.add(row)
    row.updated_at, row.message_key = now, message_key
    if not active:
        changed = row.firing
        if changed:
            await emit(session, row, recovered=True, params=params)
        row.active, row.firing, row.first_seen_at = False, False, None
        await session.flush()
        return changed
    if not row.active:
        row.active, row.first_seen_at = True, now
        row.generation += 1
    if not row.firing and row.first_seen_at and now - row.first_seen_at >= timedelta(seconds=delay):
        row.firing = True
        await emit(session, row, recovered=False, params=params)
        await session.flush()
        return True
    await session.flush()
    return False


def release_switch_key(node_id: uuid.UUID) -> str:
    return f"release_switch:{node_id}"


async def observe_release_switch(
    session: AsyncSession, node: RuntimeNode, outcome: str, detail: str, now: datetime
) -> None:
    """节点的版本切换失败或到期：心跳里上报，持续到重新安排或升级成功为止，只通知一次。"""
    key = release_switch_key(node.id)
    active = outcome in {"failed", "expired"} and node.visibility != "private"
    row = await session.get(AlertState, key)
    if active == bool(row and row.active):
        return
    await observe(
        session,
        key,
        active,
        "alert_release_switch",
        now,
        params={"runtime": node.name, "reason": " ".join(detail.split()) or outcome},
    )


@dataclass
class Backlog:
    """排队超过 `QUEUE_WAIT` 的任务按原因分开。

    Attributes:
        claimable: 有任务本来可以被认领却没人领：worker 不够或没在干活
        blocked: 同一对话前面的任务很久没有输出：{那条任务: 告警文案的参数}
        held: 不能认领、前面也没有任务在跑（工作目录未就绪、前面的任务被推迟）：[(任务, 员工名)]
    """

    claimable: bool = False
    blocked: dict[int, dict[str, object]] = field(default_factory=dict)
    held: list[tuple[int, str]] = field(default_factory=list)


async def _backlog(session: AsyncSession, now: datetime) -> Backlog:
    rows = await tasks.long_waiting(session, before=now - QUEUE_WAIT)
    out = Backlog()
    # 排在这些任务后面的只是跟着等，原因算在它们头上。
    heads = {
        (row["bot_id"], row["session_key"])
        for row in rows
        if row["workspace_ready"] and row["session_free"]
    }
    out.claimable = bool(heads)
    waiting: dict[int, set[int]] = {}
    for row in rows:
        if row["workspace_ready"] and row["session_free"]:
            continue
        if not row["workspace_ready"] or row["holder_id"] is None:
            behind_head = (row["bot_id"], row["session_key"]) in heads
            held = (row["id"], row["bot_name"])
            if not (row["workspace_ready"] and behind_head) and held not in out.held:
                out.held.append(held)
            continue
        # 已知的长等待（后台命令、sleep）也照样算没有输出：后面确实有人在等，由看告警的人判断。
        seen = [liveness.parse_time(row["holder_activity"]), row["holder_started"]]
        last = max(at for at in seen if at is not None)
        if now - last < SILENT:
            continue
        waiting.setdefault(row["holder_id"], set()).add(row["id"])
        out.blocked[row["holder_id"]] = {
            "bot": row["bot_name"],
            "task": row["holder_id"],
            "minutes": int((now - last).total_seconds() // 60),
            "waiting": len(waiting[row["holder_id"]]),
        }
    return out


async def tick(session: AsyncSession, now: datetime) -> None:
    # 失主瞬间重叠也只能有一个评估事务；限制查询和锁等待，不拖垮业务数据库。
    if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(721309130017)")):
        return
    await session.execute(text("SET LOCAL statement_timeout = 2000"))
    queued = await session.scalar(
        select(func.count()).where(Task.status == "queued", Task.run_after <= now)
    )
    backlog = await _backlog(session, now)
    await observe(
        session,
        "queue",
        (queued or 0) >= 100 or backlog.claimable,
        "alert_queue",
        now,
        delay=300,
    )
    await observe(
        session,
        "queue:held",
        bool(backlog.held),
        "alert_queue_held",
        now,
        delay=300,
        params={
            "bots": "、".join(f"「{name}」" for name in dict.fromkeys(n for _, n in backlog.held)),
            "tasks": "、".join(str(task_id) for task_id, _ in backlog.held[:5]),
        },
    )
    # 按挡住对话的那条任务报：它结束或又有输出后，不再出现在这里，由末尾的清理发恢复通知。
    for task_id, params in backlog.blocked.items():
        await observe(
            session, f"queue:blocked:{task_id}", True, "alert_queue_blocked", now, params=params
        )
    failed = await session.scalar(
        select(func.count())
        .select_from(OutboxItem)
        .where(OutboxItem.status == "failed", OutboxItem.target["alert_key"].astext.is_(None))
    )
    await observe(session, "outbox", bool(failed), "alert_outbox", now)
    recent = dict(
        (
            await session.execute(
                select(Task.status, func.count())
                .where(Task.finished_at > now - timedelta(minutes=10))
                .group_by(Task.status)
            )
        )
        .tuples()
        .all()
    )
    total = sum(recent.values())
    failures = recent.get("failed", 0) + recent.get("timed_out", 0)
    await observe(
        session,
        "task_failure",
        failures >= 5 and failures / max(total, 1) > 0.2,
        "alert_task_failure",
        now,
    )
    lost = await session.scalar(
        select(func.count())
        .select_from(Task)
        .where(Task.finished_at > now - timedelta(minutes=10), Task.error_code == "worker_lost")
    )
    await observe(session, "reaper", bool(lost), "alert_reaper", now)
    # 扫码创建企微机器人依赖未公开接口：返回结构一变就提醒管理员切到手动填写凭证。
    drifted = await session.scalar(
        select(func.count())
        .select_from(WecomBotProvision)
        .where(
            WecomBotProvision.error == "unexpected_response",
            WecomBotProvision.updated_at > now - timedelta(minutes=30),
        )
    )
    await observe(session, "wecom_provision", bool(drifted), "alert_wecom_provision", now)
    seen = {"queue", "queue:held", "outbox", "task_failure", "reaper", "wecom_provision"}
    seen |= {f"queue:blocked:{task_id}" for task_id in backlog.blocked}
    # 自动换运行时：用了跨底座、各处都没余量、候选全都没换成。按最近的记录判断，一段时间内
    # 不论涉及几位员工、几条消息都只报一次，记录不再出现后自动恢复。
    window = now - AUTO_SWITCH_WINDOW
    for key, message_key, condition in (
        (
            "auto_switch:cross_backend",
            "alert_auto_switch_cross_backend",
            (AutoSwitchEvent.outcome == "switched")
            & AutoSwitchEvent.lossy.is_(True)
            & (AutoSwitchEvent.created_at > window),
        ),
        (
            "auto_switch:no_capacity",
            "alert_auto_switch_no_capacity",
            (AutoSwitchEvent.outcome == "waiting") & (AutoSwitchEvent.resume_at > now),
        ),
        (
            "auto_switch:failed",
            "alert_auto_switch_failed",
            (AutoSwitchEvent.outcome == "failed")
            & AutoSwitchEvent.kind.is_(None)
            & ((AutoSwitchEvent.created_at > window) | (AutoSwitchEvent.resume_at > now)),
        ),
    ):
        found = await session.scalar(select(AutoSwitchEvent.id).where(condition).limit(1))
        seen.add(key)
        await observe(session, key, found is not None, message_key, now)
    # 工作目录：有员工的目录超过了换机上限（额度用完时换不动）、有节点的盘快满了。按节点最近
    # 一次上报的占用判断，清理之后的下一次上报自动恢复。
    from coreman.core.bots import workspace_usage

    alarms = await workspace_usage.alarms(session)
    for key, message_key, active in (
        ("workspace:oversize", "alert_workspace_oversize", alarms["oversize"]),
        ("workspace:disk", "alert_workspace_disk", alarms["low_disk"]),
    ):
        seen.add(key)
        await observe(session, key, active, message_key, now)
    # 私有运行时多是成员自己的电脑，合盖、关机都是常态，不通知管理员。
    for identity, name, provider, state, detail in await session.execute(
        select(
            RelayServer.id,
            func.coalesce(RuntimeNode.name, RelayServer.name),
            RelayServer.model_provider,
            RelayServer.health_status,
            RelayServer.health_detail,
        )
        .outerjoin(RuntimeNode, RuntimeNode.id == RelayServer.runtime_node_id)
        .where(RelayServer.is_active, RelayServer.visibility != "private")
    ):
        key = f"relay:{identity}"
        seen.add(key)
        await observe(
            session,
            key,
            state not in {"healthy", "unknown"},
            "alert_relay",
            now,
            delay=RELAY_HOLDOFF_MINUTES * 60,
            params={
                "runtime": name,
                "provider": provider,
                "minutes": RELAY_HOLDOFF_MINUTES,
                "reason": " ".join((detail or state).split()),
            },
        )
    for identity, state, heartbeat in await session.execute(
        select(Bot.id, BotLease.connection_state, BotLease.heartbeat_at)
        .outerjoin(BotLease, BotLease.bot_id == Bot.id)
        .where(Bot.enabled, Bot.kind == "standard")
    ):
        key = f"gateway:{identity}"
        seen.add(key)
        disconnected = (
            state != "subscribed" or heartbeat is None or now - heartbeat > timedelta(seconds=30)
        )
        await observe(
            session,
            key,
            disconnected,
            "alert_gateway",
            now,
            delay=0 if state in {"kicked", "auth_failed"} else 300,
        )
    # 个人助理：连接按应用认领，一条连接服务该应用下所有人，告警也按应用报。
    for identity, state, heartbeat in await session.execute(
        select(PlatformApp.id, AppLease.connection_state, AppLease.heartbeat_at)
        .outerjoin(AppLease, AppLease.app_id == PlatformApp.id)
        .where(
            PlatformApp.platform == "feishu",
            PlatformApp.enabled,
            PlatformApp.capabilities.contains(["assistant"]),
            PlatformApp.app_id.is_not(None),
        )
    ):
        key = f"gateway:app:{identity}"
        seen.add(key)
        disconnected = (
            state != "subscribed" or heartbeat is None or now - heartbeat > timedelta(seconds=30)
        )
        await observe(
            session,
            key,
            disconnected,
            "alert_gateway",
            now,
            delay=0 if state in {"kicked", "auth_failed"} else 300,
        )
    # 版本切换的告警由节点心跳维护（见 observe_release_switch），这里只清已停用的节点。
    seen |= {
        release_switch_key(node_id)
        for node_id in await session.scalars(select(RuntimeNode.id).where(RuntimeNode.is_active))
    }
    # 删除/停用实例后清除旧告警，避免永久悬挂。
    for row in await session.scalars(
        select(AlertState).where(AlertState.active, AlertState.key.not_in(seen))
    ):
        await observe(session, row.key, False, row.message_key, now)
