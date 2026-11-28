"""自动切换记录（auto_switch_events）：只读列表，ai_committee / platform_admin 可见。

每条是一次决定：哪位员工、因为什么、从哪换到哪、结果如何。全平台档位为「只记录」时，记的是
「此刻会换到哪」，用来在打开自动切换之前对照决策是否合理。个人助理只对所有者可见，这里不列。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session
from coreman.api.pagination import PageParams, paginate
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, User
from coreman.core.relay.labels import load_nodes, relay_label
from coreman.core.timeutils import aware_utc

router = APIRouter(
    prefix="/api/admin/auto-switch-events",
    tags=["auto-switch"],
    dependencies=[Depends(verify_csrf)],
)
_READERS = require_roles("ai_committee", "platform_admin")
Outcome = Literal["observed", "switched", "waiting", "failed", "skipped"]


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
    outcome: Outcome | None = None,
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
    if outcome is not None:
        stmt = stmt.where(AutoSwitchEvent.outcome == outcome)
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
