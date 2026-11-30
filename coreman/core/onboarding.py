"""首次上手引导：各步的完成状态都按实时数据算，不另存进度。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import cast, exists, select
from sqlalchemy.dialects.postgresql import JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, BotLease, ChatLog, RuntimeNode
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
    last = None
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
            }
        first_done = (
            await session.scalar(
                select(ChatLog.id)
                .where(ChatLog.bot_id == bot.id, ChatLog.status == "success")
                .limit(1)
            )
        ) is not None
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
