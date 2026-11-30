"""首次上手引导：各步的完成状态都按实时数据算，不另存进度。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, BotLease, ChatLog, RuntimeNode
from coreman.core.runtime_nodes.transport import now, online
from coreman.core.settings_store import SettingsStore

KEY = "onboarding_completed_at"
LEASE_FRESH = timedelta(seconds=30)


async def is_completed(store: SettingsStore) -> bool:
    return bool(await store.get(KEY))


async def mark_completed(store: SettingsStore, user_id: uuid.UUID) -> str:
    current = await store.get(KEY)
    if current:
        return str(current)
    stamp = now().isoformat()
    await store.set(KEY, stamp, updated_by=user_id)
    return stamp


def _providers(node: RuntimeNode) -> dict[str, dict[str, Any]]:
    caps = node.capabilities or {}
    return {
        p: {"installed": bool(c.get("installed")), "login": c.get("login", "unknown")}
        for p, c in caps.items()
        if isinstance(c, dict)
    }


def _ready(node: RuntimeNode) -> bool:
    return (
        node.is_active
        and online(node)
        and any(c["installed"] and c["login"] == "ready" for c in _providers(node).values())
    )


async def onboarding_status(
    session: AsyncSession, store: SettingsStore, public_base_url: str, deployment: str
) -> dict[str, Any]:
    nodes = list(
        await session.scalars(select(RuntimeNode).order_by(RuntimeNode.created_at.desc()).limit(5))
    )
    runtime = {
        "done": any(_ready(n) for n in nodes),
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
