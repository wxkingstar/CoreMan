"""运行时实例遥测。节点派生的上报令牌只能操作所属实例，签名调用方必须有 relay scope。"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session
from coreman.api.errors import ApiError
from coreman.api.infra_auth import require_scope, signed_client
from coreman.core.crypto import DecryptError
from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay.custom_providers import load_bindings
from coreman.core.relay.models import effective_models, load_catalog
from coreman.core.relay.observations import HealthObservation, save_health, telemetry_view
from coreman.core.relay.quota import Quota, save_quota

router = APIRouter(tags=["infra-relay"])
RELAY_SCOPE = require_scope("relay")


class ReportTarget(BaseModel):
    server_id: uuid.UUID | None = None
    name: str | None = Field(default=None, max_length=100)
    model_provider: str | None = Field(default=None, max_length=100)


class QuotaReport(ReportTarget):
    rate_limits: Quota


class HealthReport(ReportTarget, HealthObservation):
    pass


async def target(
    request: Request, body: ReportTarget, session: AsyncSession, *, scope: str = "relay"
) -> RelayServer:
    authorization = request.headers.get("Authorization", "")
    bearer = authorization.startswith("Bearer ")
    if not bearer:
        client = await signed_client(request, session)
        await require_scope(scope)(client, session)
    if body.server_id is None:
        raise ApiError(422, 422, "需要 server_id")
    stmt = select(RelayServer).where(RelayServer.is_active, RelayServer.id == body.server_id)
    if body.name:
        stmt = stmt.where(RelayServer.name == body.name)
    if body.model_provider:
        stmt = stmt.where(RelayServer.model_provider == body.model_provider)
    rows = list((await session.execute(stmt)).scalars())
    if bearer:
        raw = authorization.removeprefix("Bearer ")
        valid = []
        if 16 <= len(raw) <= 512:
            for row in rows:
                if not row.agent_token_enc:
                    continue
                try:
                    token = request.app.state.cipher.decrypt(
                        row.agent_token_enc, "relay_servers.agent_token_enc"
                    )
                except DecryptError:
                    continue
                if secrets.compare_digest(raw.encode(), token.encode()):
                    valid.append(row)
        if len(valid) != 1:
            raise ApiError(401, 401, "实例令牌无效或目标不匹配")
        return valid[0]
    if not rows:
        raise ApiError(404, 404, "未找到对应的实例")
    if len(rows) != 1:
        raise ApiError(409, 409, "目标不唯一，请补充 server_id 或名称")
    return rows[0]


@router.post("/api/infra/relay/rate-limits")
async def rate_limits(
    body: QuotaReport, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    relay = await target(request, body, session)
    await save_quota(session, relay.id, body.rate_limits)
    await session.commit()
    return {"success": True, "code": 0, "data": None}


@router.post("/api/infra/relay/health")
async def health(
    body: HealthReport, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    relay = await target(request, body, session)
    await save_health(session, relay.id, body)
    await session.commit()
    return {"success": True, "code": 0, "data": None}


@router.get("/api/infra/relay/servers", dependencies=[Depends(RELAY_SCOPE)])
@router.get(
    "/api/robot/clawrelay-servers", dependencies=[Depends(RELAY_SCOPE)], include_in_schema=False
)
async def servers(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    stmt = (
        select(RelayServer, RuntimeNode)
        .outerjoin(RuntimeNode, RuntimeNode.id == RelayServer.runtime_node_id)
        .where(RelayServer.is_active, RelayServer.runtime_node_id.is_not(None))
        .order_by(RelayServer.name)
    )
    catalog = await load_catalog(session)
    rows = (await session.execute(stmt)).all()
    bindings = await load_bindings(session, {r.id for r, _ in rows})
    data = []
    for r, node in rows:
        relay_bindings = bindings.get(r.id, [])
        capabilities = node.capabilities if node is not None else None
        heartbeat_at = node.heartbeat_at if node is not None else None
        eff = effective_models(r, catalog, relay_bindings, node=node)
        item = {
            key: getattr(r, key)
            for key in (
                "name",
                "model_provider",
                "supported_models_mode",
                "allow_subscription_models",
                "description",
                "is_active",
                "health_status",
                "health_checked_at",
                "health_detail",
                "health_latency_ms",
                "health_fail_count",
                "rate_limit_5h_used_pct",
                "rate_limit_5h_resets_at",
                "rate_limit_7d_used_pct",
                "rate_limit_7d_resets_at",
                "rate_limit_probed_at",
            )
        }
        item.update(
            id=str(r.id),
            runtime_node_id=str(r.runtime_node_id),
            relay_url=r.relay_url,
            configured_supported_models=r.supported_models,
            effective_supported_models=eff,
            supported_models=eff,
            team=str(r.team_id) if r.team_id else None,
            client_metadata=client_metadata(capabilities, r.model_provider, heartbeat_at),
            **telemetry_view(r),
        )
        data.append(item)
    return {"success": True, "code": 0, "data": data}


def client_metadata(
    capabilities: object, provider: str, observed_at: datetime | None
) -> dict[str, Any]:
    """Project only non-secret client facts; heartbeat is not an inference check."""
    capability = capabilities.get(provider) if isinstance(capabilities, dict) else None
    if not isinstance(capability, dict):
        return {}
    result: dict[str, Any] = {"observed_at": observed_at}
    if isinstance(capability.get("installed"), bool):
        result["installed"] = capability["installed"]
    login = capability.get("login")
    result["login"] = login if login in ("ready", "required", "unknown") else "unknown"
    version = capability.get("version")
    result["version"] = version[:100] if isinstance(version, str) else ""
    if isinstance(capability.get("plan_type"), str):
        result["plan_type"] = capability["plan_type"][:40]
    if isinstance(capability.get("account_verified"), bool):
        result["account_verified"] = capability["account_verified"]
    return result
