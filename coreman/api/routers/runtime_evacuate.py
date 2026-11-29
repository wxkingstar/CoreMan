"""迁出一台运行时节点上的全部员工：平台管理员与 AI 委员会在节点上发起（与席位管理同一组角色）。

怎么挑目标、怎么排作业都在 `coreman.core.bots.evacuate`；这里只做入口：`dry_run=true` 返回每位
员工会换到哪（什么都不写），不带就真的排切换作业，每位员工一个，同一台节点的一个一个做，进度看
各自的切换作业或自动切换记录（trigger=manual_evacuate）。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import record_audit
from coreman.core.bots import evacuate
from coreman.core.db.models import RuntimeNode, User
from coreman.core.relay.models import Backend
from coreman.core.runtime_nodes.transport import online

router = APIRouter(prefix="/api/admin/runtime-nodes", dependencies=[Depends(verify_csrf)])
MANAGERS = require_roles("ai_committee", "platform_admin")


class EvacuateIn(BaseModel):
    # 只迁这种 AI 上的员工；不填就是这台节点上的全部。
    provider: Backend | None = None
    # 允许把员工换到另一种 AI 上（模型会变）。默认不允许：只有另一种 AI 可去的员工留在原处。
    cross_backend: bool = False


@router.post("/{node_id}/evacuate")
async def evacuate_node(
    node_id: uuid.UUID,
    request: Request,
    body: EvacuateIn | None = None,
    dry_run: bool = False,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """给这台节点上的每位员工挑一个别的节点上的实例并排切换作业；`dry_run=true` 只返回方案。

    节点要在线：换运行时要从它读取员工的工作目录与记忆。正在排空（不再接新对话）的节点可以迁，
    那正是维护前的做法。
    """
    node = await session.get(RuntimeNode, node_id)
    if node is None:
        raise not_found("运行时不存在")
    if not node.is_active or not online(node):
        raise ApiError(
            409,
            409,
            "运行时不在线：换运行时要从它读取员工的工作目录与记忆。请等它上线后再迁出，"
            "或逐个员工手动切换并选择「使用已有目录」",
        )
    provider = body.provider if body else None
    cross_backend = bool(body and body.cross_backend)
    name, actor_id, draining = node.name, actor.id, bool(node.draining)
    # 下面逐个员工各开各的短事务，不占着这个请求的事务。
    await session.commit()
    report = await evacuate.evacuate(
        request.app.state.session_factory,
        node_id=node_id,
        provider=provider,
        actor_id=actor_id,
        dry_run=dry_run,
        cross_backend=cross_backend,
        ip=client_ip(request),
        now=datetime.now(UTC),
    )
    counts = report.counts()
    if not dry_run and counts.get("queued"):
        await record_audit(
            session,
            action="runtime.evacuate",
            actor_id=actor_id,
            actor_login=actor.login_name,
            target_type="runtime_node",
            target_id=str(node_id),
            diff={
                "provider": [None, provider],
                "cross_backend": [None, cross_backend],
                "queued": [None, counts["queued"]],
            },
            ip=client_ip(request),
        )
        await session.commit()
    return {
        "code": 0,
        "data": {
            "node": {"id": str(node_id), "name": name},
            "provider": provider,
            "dry_run": dry_run,
            "cross_backend": cross_backend,
            # 节点此刻是否在排空：没在排空时，别的切换（自动切换、另一次迁出、手动切换）仍可能把
            # 员工换到这台节点上。平台不替管理员排空，只在对话框与命令行里提醒。
            "draining": draining,
            "items": [item.as_json() for item in report.items],
            "counts": counts,
            # 只因为没允许换到另一种 AI 而留在原处的员工数。
            "cross_only": report.cross_only(),
            "assistants": report.assistants,
            # 已经换到别处的员工留在这台节点上的东西（上限）：节点停掉之前最好等它们清零。
            "left_behind": {
                "sessions": report.sessions_left,
                "background_runs": report.background_left,
            },
        },
    }
