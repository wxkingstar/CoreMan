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
from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, Task, User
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
Trigger = Literal[
    "pre_turn", "limit_hit", "manual_evacuate", "dispatcher_request", "seat_paused", "node_offline"
]
# 页面上一并显示的另外三个开关（都是 off / on，默认 off）：会话状态镜像、跨存储增量同步、
# 依赖目录跟着走。它们各自的含义见 docs/features/runtime-auto-switch.md。
GATE_KEYS = ("session_state_mirror", "workspace_delta_sync", "workspace_env_carry")
# 排队中的切换最多列这么多条：正常只有几条，迁出整台节点时也就几十条。
PENDING_LIMIT = 200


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


def pending_out(task: Task, bot: Bot | None, labels: dict[uuid.UUID, str]) -> dict[str, Any] | None:
    """一个还没结束的切换作业：载荷里的 `auto` 与结束时写进记录的是同一份（见 `relay_done`）。"""
    info: dict[str, Any] = (task.payload or {}).get("auto") or {}
    source: dict[str, Any] = info.get("origin") or {}
    candidate: dict[str, Any] = info.get("candidate") or {}
    try:
        from_id = uuid.UUID(str(source["relay_id"])) if source.get("relay_id") else None
        target_id = uuid.UUID(str(task.payload["target_relay_server_id"]))
    except (KeyError, ValueError):
        return None
    return {
        "task_id": task.id,
        "bot_id": str(task.bot_id),
        "bot_key": bot.bot_key if bot else None,
        "bot_name": bot.name if bot else None,
        "trigger": info.get("trigger") or "limit_hit",
        # queued：还在队列里；running：已开始，员工已隔离，在等手上这一轮结束或正在迁移。
        "state": "queued" if task.status == "queued" else "running",
        "queued_at": info.get("at"),
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "from_runtime": labels.get(from_id) if from_id else None,
        "from_seat_id": source.get("seat_id"),
        "from_account": source.get("account"),
        "tier": candidate.get("tier"),
        "kind": candidate.get("kind"),
        "target_runtime": labels.get(target_id),
        "target_seat_id": candidate.get("seat_id"),
        "target_account": candidate.get("account"),
        "lossy": bool(candidate.get("lossy")),
    }


@router.get("/pending")
async def list_pending(
    _: User = Depends(_READERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """排了作业、还没有结论的切换（自动切换、迁出节点、调度员替人换的）。作业结束才写进记录，
    在那之前只在这里看得到。"""
    tasks = list(
        await session.scalars(
            select(Task)
            .join(Bot, Bot.id == Task.bot_id)
            .where(
                Bot.kind == "standard",
                Task.kind == "relay_switch",
                Task.status.in_(("queued", "claimed", "running")),
                Task.payload.has_key("auto"),
            )
            .order_by(Task.id)
            .limit(PENDING_LIMIT)
        )
    )
    bots = {
        b.id: b
        for b in await session.scalars(select(Bot).where(Bot.id.in_({t.bot_id for t in tasks})))
    }
    relay_ids: set[uuid.UUID] = set()
    for t in tasks:
        for raw in (
            ((t.payload.get("auto") or {}).get("origin") or {}).get("relay_id"),
            t.payload.get("target_relay_server_id"),
        ):
            try:
                relay_ids.add(uuid.UUID(str(raw)))
            except ValueError:
                pass
    relays = list(await session.scalars(select(RelayServer).where(RelayServer.id.in_(relay_ids))))
    nodes = await load_nodes(session, relays)
    labels = {r.id: relay_label(r, nodes.get(r.runtime_node_id)) for r in relays}
    items = [pending_out(t, bots.get(t.bot_id), labels) for t in tasks]
    return {"code": 0, "data": {"items": [i for i in items if i is not None]}}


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
