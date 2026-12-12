"""事务化告警边沿，只有 scheduler leader 评估，通知复用持久出站箱。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox
from coreman.core.db.models import (
    AlertState,
    AppLease,
    AutoSwitchEvent,
    Bot,
    BotLease,
    OutboxItem,
    PlatformApp,
    RelayServer,
    Setting,
    Task,
    User,
    UserIdentity,
    WecomBotProvision,
)
from coreman.core.i18n.messages import msg

# 自动换运行时的告警按这么久之内的记录判断。
AUTO_SWITCH_WINDOW = timedelta(minutes=30)


async def emit(session: AsyncSession, row: AlertState, *, recovered: bool) -> None:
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
        content = (
            msg("alert_recovered" if recovered else "alert_firing", user.locale or "zh")
            + "\n"
            + msg(row.message_key, user.locale or "zh")
        )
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
            await emit(session, row, recovered=True)
        row.active, row.firing, row.first_seen_at = False, False, None
        await session.flush()
        return changed
    if not row.active:
        row.active, row.first_seen_at = True, now
        row.generation += 1
    if not row.firing and row.first_seen_at and now - row.first_seen_at >= timedelta(seconds=delay):
        row.firing = True
        await emit(session, row, recovered=False)
        await session.flush()
        return True
    await session.flush()
    return False


async def tick(session: AsyncSession, now: datetime) -> None:
    # 失主瞬间重叠也只能有一个评估事务；限制查询和锁等待，不拖垮业务数据库。
    if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(721309130017)")):
        return
    await session.execute(text("SET LOCAL statement_timeout = 2000"))
    queued, oldest = (
        await session.execute(
            select(func.count(), func.min(Task.run_after)).where(
                Task.status == "queued", Task.run_after <= now
            )
        )
    ).one()
    await observe(
        session,
        "queue",
        queued >= 100 or bool(oldest and now - oldest > timedelta(seconds=300)),
        "alert_queue",
        now,
        delay=300,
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
    seen = {"queue", "outbox", "task_failure", "reaper", "wecom_provision"}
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
    for identity, state in await session.execute(
        select(RelayServer.id, RelayServer.health_status).where(RelayServer.is_active)
    ):
        key = f"relay:{identity}"
        seen.add(key)
        await observe(session, key, state not in {"healthy", "unknown"}, "alert_relay", now)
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
    # 删除/停用实例后清除旧告警，避免永久悬挂。
    for row in await session.scalars(
        select(AlertState).where(AlertState.active, AlertState.key.not_in(seen))
    ):
        await observe(session, row.key, False, row.message_key, now)
