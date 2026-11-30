"""首次上手引导的状态与完成标记（平台管理员）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session, get_store
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import record_audit
from coreman.core.db.models import User
from coreman.core.onboarding import mark_completed, onboarding_status
from coreman.core.settings_store import SettingsStore

router = APIRouter(
    prefix="/api/admin/onboarding", tags=["onboarding"], dependencies=[Depends(verify_csrf)]
)
_ADMINS = require_roles("platform_admin")


@router.get("")
async def status(
    request: Request,
    _: User = Depends(_ADMINS),
    session: AsyncSession = Depends(get_session),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    cfg = request.app.state.settings
    data = await onboarding_status(session, store, cfg.public_base_url, cfg.deployment)
    return {"code": 0, "data": data}


@router.post("/complete")
async def complete(
    request: Request,
    actor: User = Depends(_ADMINS),
    session: AsyncSession = Depends(get_session),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    stamp, created = await mark_completed(store, actor.id)
    if created:  # 重复提交不再记审计
        await record_audit(
            session,
            action="onboarding.complete",
            actor_id=actor.id,
            actor_login=actor.login_name,
            target_type="settings",
            target_id="onboarding_completed_at",
            diff={"onboarding_completed_at": [None, stamp]},
            ip=client_ip(request),
        )
        await session.commit()
    return {"code": 0, "data": {"completed_at": stamp}}
