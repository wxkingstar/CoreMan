"""自动切换记录（auto_switch_events）：只读列表，ai_committee / platform_admin 可见。

每条是一次决定：哪位员工、因为什么、从哪换到哪、结果如何。全平台档位为「只记录」时，记的是
「此刻会换到哪」，用来在打开自动切换之前对照决策是否合理。个人助理只对所有者可见，这里不列。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session, get_store
from coreman.api.pagination import PageParams, paginate
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.bots import auto_switch
from coreman.core.chat import handoff
from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, User
from coreman.core.relay.labels import load_nodes, relay_label
from coreman.core.settings_store import SettingsStore
from coreman.core.timeutils import aware_utc

router = APIRouter(
    prefix="/api/admin/auto-switch-events",
    tags=["auto-switch"],
    dependencies=[Depends(verify_csrf)],
)
_READERS = require_roles("ai_committee", "platform_admin")
Outcome = Literal["observed", "switched", "waiting", "failed", "skipped"]
Trigger = Literal["pre_turn", "limit_hit", "manual_evacuate", "dispatcher_request", "seat_paused"]
# 页面上一并显示的另外三个开关（都是 off / on，默认 off）：会话状态镜像、跨存储增量同步、
# 依赖目录跟着走。它们各自的含义见 docs/features/runtime-auto-switch.md。
GATE_KEYS = ("session_state_mirror", "workspace_delta_sync", "workspace_env_carry")


def event_out(
    row: AutoSwitchEvent, bot: Bot | None, labels: dict[uuid.UUID, str]
) -> dict[str, Any]:
    return {
        "id": row.id,
        "created_at": row.created_at.isoformat(),
        "bot_id": str(row.bot_id),
        "bot_key": bot.bot_key if bot else None,
        "bot_name": bot.name if bot else None,
        "trigger": row.trigger,
        "mode": row.mode,
        "from_relay_id": str(row.from_relay_id) if row.from_relay_id else None,
        "from_runtime": labels.get(row.from_relay_id) if row.from_relay_id else None,
        "from_seat_id": row.from_seat_id,
        "from_account": row.from_account,
        "tier": row.tier,
        "kind": row.kind,
        "target_relay_id": str(row.target_relay_id) if row.target_relay_id else None,
        "target_runtime": labels.get(row.target_relay_id) if row.target_relay_id else None,
        "target_seat_id": row.target_seat_id,
        "target_account": row.target_account,
        "outcome": row.outcome,
        "lossy": row.lossy,
        "duration_ms": row.duration_ms,
        "detail": row.detail,
        "error": row.error,
        "resume_at": row.resume_at.isoformat() if row.resume_at else None,
    }


@router.get("")
async def list_events(
    bot_id: uuid.UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    outcome: Outcome | None = None,
    trigger: Trigger | None = None,
    _: User = Depends(_READERS),
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    stmt = (
        select(AutoSwitchEvent)
        .join(Bot, Bot.id == AutoSwitchEvent.bot_id)
        .where(Bot.kind == "standard")
        .order_by(AutoSwitchEvent.id.desc())
    )
    if bot_id is not None:
        stmt = stmt.where(AutoSwitchEvent.bot_id == bot_id)
    if since is not None:
        stmt = stmt.where(AutoSwitchEvent.created_at >= aware_utc(since))
    if until is not None:
        stmt = stmt.where(AutoSwitchEvent.created_at <= aware_utc(until))
    if outcome is not None:
        stmt = stmt.where(AutoSwitchEvent.outcome == outcome)
    if trigger is not None:
        stmt = stmt.where(AutoSwitchEvent.trigger == trigger)
    page = await paginate(session, stmt, params)
    rows: list[AutoSwitchEvent] = page["items"]
    bots = {
        b.id: b
        for b in await session.scalars(select(Bot).where(Bot.id.in_({r.bot_id for r in rows})))
    }
    relay_ids = {i for r in rows for i in (r.from_relay_id, r.target_relay_id) if i}
    relays = list(await session.scalars(select(RelayServer).where(RelayServer.id.in_(relay_ids))))
    nodes = await load_nodes(session, relays)
    labels = {r.id: relay_label(r, nodes.get(r.runtime_node_id)) for r in relays}
    return {
        "code": 0,
        "data": {**page, "items": [event_out(r, bots.get(r.bot_id), labels) for r in rows]},
    }


@router.get("/gates")
async def gates(
    request: Request,
    _: User = Depends(_READERS),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    """自动切换相关的几个开关此刻的状态，给记录页顶上的那一栏用。只读：档位在平台设置里改，
    另外三个开关用设置接口或命令行改，接续摘要的模型在部署的环境变量里配。"""
    data: dict[str, Any] = {"auto_switch_mode": await auto_switch.mode(store)}
    for key in GATE_KEYS:
        data[key] = "on" if await store.get(key, default="off") == "on" else "off"
    # 跨底座的接续摘要：部署配了摘要模型才有（没配时换底座带的是最近的对话原文）。用到它的是
    # worker 进程；这里按接口进程自己读到的同一组环境变量判断，两类进程配得不一样时以 worker 为准。
    data["handoff_summary"] = handoff.from_settings(request.app.state.settings) is not None
    return {"code": 0, "data": data}
