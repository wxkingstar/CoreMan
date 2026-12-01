"""首次上手引导：各步的完成状态都按实时数据算，不另存进度。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import cast, exists, select
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    Bot,
    BotLease,
    ChatLog,
    FeishuDelivery,
    OutboxItem,
    RuntimeNode,
)
from coreman.core.runtime_nodes.transport import ONLINE_SECONDS, now, online
from coreman.core.settings_store import SettingsStore

KEY = "onboarding_completed_at"
LEASE_FRESH = timedelta(seconds=30)


async def is_completed(store: SettingsStore) -> bool:
    return bool(await store.get(KEY))


async def mark_completed(store: SettingsStore, user_id: uuid.UUID) -> tuple[str, bool]:
    """写入完成时间；返回（完成时间，这次是否新写入）。已完成的原样返回旧时间。"""
    current = await store.get(KEY)
    if current:
        return str(current), False
    stamp = now().isoformat()
    await store.set(KEY, stamp, updated_by=user_id)
    return stamp, True


def _providers(node: RuntimeNode) -> dict[str, dict[str, Any]]:
    caps = node.capabilities or {}
    return {
        p: {"installed": bool(c.get("installed")), "login": c.get("login", "unknown")}
        for p, c in caps.items()
        if isinstance(c, dict)
    }


# 至少一种 AI 已安装且已登录（与 `_providers` 的取值口径一致）。
READY_LOGIN = '$.* ? (@.installed == true && @.login == "ready")'


async def _delivery(session: AsyncSession, platform: str, task_id: int | None) -> dict[str, Any]:
    """一轮回复有没有送到聊天里：delivered / sending / failed（带飞书给的错误）。

    只有飞书的回复要另调开放接口发出去（流式卡片，失败多次后改发文本）；企业微信随长连接
    回复，没有单独的投递记录，做完即送达。"""
    if platform != "feishu" or task_id is None:
        return {"state": "delivered", "error": None}
    row = (
        await session.execute(
            select(
                FeishuDelivery.message_id,
                FeishuDelivery.failures,
                FeishuDelivery.last_error,
                FeishuDelivery.fallback,
            ).where(FeishuDelivery.task_id == task_id)
        )
    ).first()
    if row is None:
        return {"state": "sending", "error": None}
    message_id, failures, last_error, fallback = row
    if message_id:
        return {"state": "delivered", "error": None}
    if fallback:
        # 卡片发不出去后改发文本：看那几条出站消息。
        statuses = (
            await session.execute(
                select(OutboxItem.status, OutboxItem.last_error).where(
                    OutboxItem.payload["_typing_task_id"].astext == str(task_id)
                )
            )
        ).all()
        if any(status == "sent" for status, _ in statuses):
            return {"state": "delivered", "error": None}
        failed = [error for status, error in statuses if status in ("failed", "skipped")]
        if failed:
            return {"state": "failed", "error": failed[0] or last_error}
    if failures:
        return {"state": "failed", "error": last_error}
    return {"state": "sending", "error": None}


async def onboarding_status(
    session: AsyncSession, store: SettingsStore, public_base_url: str, deployment: str
) -> dict[str, Any]:
    nodes = list(
        await session.scalars(
            select(RuntimeNode)
            .where(RuntimeNode.is_active)
            .order_by(RuntimeNode.created_at.desc())
            .limit(5)
        )
    )
    ready = await session.scalar(
        select(
            exists().where(
                RuntimeNode.is_active,
                RuntimeNode.heartbeat_at > now() - timedelta(seconds=ONLINE_SECONDS),
                RuntimeNode.capabilities.op("@?")(cast(READY_LOGIN, JSONPATH)),
            )
        )
    )
    runtime = {
        "done": bool(ready),
        "nodes": [
            {"id": str(n.id), "name": n.name, "online": online(n), "providers": _providers(n)}
            for n in nodes
        ],
    }
    row = (
        await session.execute(
            select(Bot, BotLease)
            .outerjoin(BotLease, BotLease.bot_id == Bot.id)
            .where(Bot.enabled, Bot.kind == "standard")
            .order_by(Bot.created_at.desc())
            .limit(1)
        )
    ).first()
    bot_out = None
    bot_done = False
    last: dict[str, Any] | None = None
    first_done = False
    if row is not None:
        bot, lease = row
        state = lease.connection_state if lease else "disconnected"
        beat = lease.heartbeat_at if lease else None
        bot_done = state == "subscribed" and beat is not None and now() - beat <= LEASE_FRESH
        bot_out = {
            "id": str(bot.id),
            "name": bot.name,
            "platform": bot.platform,
            "connection_state": state,
            "heartbeat_at": beat.isoformat() if beat else None,
        }
        log = await session.scalar(
            select(ChatLog)
            .where(ChatLog.bot_id == bot.id)
            .order_by(ChatLog.request_at.desc())
            .limit(1)
        )
        if log is not None:
            last = {
                "status": log.status,
                "error_code": log.error_code,
                "error_message": log.error_message,
                "request_at": log.request_at.isoformat() if log.request_at else None,
                "delivery": None,
            }
            if log.status == "success":
                last["delivery"] = await _delivery(session, bot.platform, log.task_id)
        # 回复要真送到聊天里才算：AI 做完了、但飞书拒发（例如 21001 不给令牌）时用户什么也收不到。
        succeeded = await session.scalars(
            select(ChatLog.task_id)
            .where(ChatLog.bot_id == bot.id, ChatLog.status == "success")
            .order_by(ChatLog.request_at.desc())
            .limit(5)
        )
        for task_id in succeeded:
            if (await _delivery(session, bot.platform, task_id))["state"] == "delivered":
                first_done = True
                break
    return {
        "completed_at": await store.get(KEY),
        "public_base_url": public_base_url,
        "deployment": deployment,
        "steps": {
            "runtime": runtime,
            "bot": {"done": bot_done, "bot": bot_out},
            "first_message": {"done": first_done, "last": last},
        },
    }
