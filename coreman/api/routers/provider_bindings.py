"""运行时实例的外部模型供应商绑定（`/api/admin/relay-servers/{id}/provider-bindings`）。"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.permissions import require_roles
from coreman.api.routers.relay_servers import _one_out, load_relay
from coreman.api.security import verify_csrf
from coreman.core.audit import diff_dict, record_audit
from coreman.core.db.models import (
    ModelProvider,
    RelayProviderBinding,
    RelayServer,
    RuntimeNode,
    User,
)
from coreman.core.relay.custom_providers import (
    CustomProviderError,
    assistant_only_reason,
    binding_summary,
    load_binding_by_id,
    load_bindings_for_relay,
    sync_external_only_health,
    validate_binding_target,
)

router = APIRouter(
    prefix="/api/admin/relay-servers",
    tags=["provider-bindings"],
    dependencies=[Depends(verify_csrf)],
)
_MANAGERS = require_roles("ai_committee", "platform_admin")


class BindingIn(BaseModel):
    provider_id: uuid.UUID
    protocol: str | None = None
    allowed_models: list[str] = Field(min_length=1, max_length=200)
    is_active: bool = True


class BindingPatch(BaseModel):
    protocol: str | None = None
    allowed_models: list[str] | None = Field(default=None, min_length=1, max_length=200)
    is_active: bool | None = None


class SubscriptionModelsIn(BaseModel):
    allow_subscription_models: bool


def _binding_out(relay: RelayServer, binding: RelayProviderBinding) -> dict[str, Any]:
    return {
        "relay_server_id": str(binding.relay_server_id),
        **binding_summary(relay, binding),
        "created_at": binding.created_at,
        "updated_at": binding.updated_at,
    }


async def _node_for(session: AsyncSession, relay: RelayServer) -> RuntimeNode | None:
    return await session.get(RuntimeNode, relay.runtime_node_id) if relay.runtime_node_id else None


async def _validate_binding(
    session: AsyncSession,
    relay: RelayServer,
    provider: ModelProvider,
    protocol: str | None,
    allowed_models: list[str],
) -> tuple[str, list[str]]:
    node = await _node_for(session, relay)
    reason = await assistant_only_reason(session, relay, node)
    if reason is not None:
        raise ApiError(422, 422, reason)
    try:
        return validate_binding_target(relay, node, protocol, provider, allowed_models)
    except CustomProviderError as exc:
        raise ApiError(422, 422, str(exc)) from exc


@router.get("/{relay_id}/provider-bindings")
async def list_bindings(
    relay_id: uuid.UUID,
    _: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    relay = await load_relay(session, relay_id)
    bindings = await load_bindings_for_relay(session, relay.id)
    return {"code": 0, "data": [_binding_out(relay, binding) for binding in bindings]}


@router.post("/{relay_id}/provider-bindings", status_code=201)
async def create_binding(
    relay_id: uuid.UUID,
    body: BindingIn,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    relay = await load_relay(session, relay_id)
    provider = await session.get(ModelProvider, body.provider_id)
    if provider is None:
        raise not_found("外部模型供应商不存在")
    duplicate = await session.scalar(
        select(RelayProviderBinding.id)
        .where(
            RelayProviderBinding.relay_server_id == relay.id,
            RelayProviderBinding.provider_id == provider.id,
        )
        .limit(1)
    )
    if duplicate is not None:
        raise ApiError(409, 409, "该实例已绑定这个供应商")
    protocol, models = await _validate_binding(
        session, relay, provider, body.protocol, body.allowed_models
    )
    binding = RelayProviderBinding(
        relay_server_id=relay.id,
        provider_id=provider.id,
        protocol=protocol,
        allowed_models=models,
        is_active=body.is_active,
    )
    binding.provider = provider
    session.add(binding)
    await session.flush()
    await sync_external_only_health(session, [relay])
    after = {
        "relay_server_id": str(relay.id),
        "provider_id": str(provider.id),
        "protocol": protocol,
        "allowed_models": models,
        "is_active": body.is_active,
    }
    await record_audit(
        session,
        action="relay.provider_binding.create",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="relay_provider_binding",
        target_id=str(binding.id),
        diff=diff_dict({}, after),
        ip=client_ip(request),
    )
    await session.commit()
    loaded = await load_binding_by_id(session, binding.id)
    assert loaded is not None
    return {"code": 0, "data": _binding_out(relay, loaded)}


@router.patch("/{relay_id}/provider-bindings/{binding_id}")
async def update_binding(
    relay_id: uuid.UUID,
    binding_id: uuid.UUID,
    body: BindingPatch,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    relay = await load_relay(session, relay_id)
    binding = await load_binding_by_id(session, binding_id)
    if binding is None or binding.relay_server_id != relay.id:
        raise not_found("绑定不存在")
    fields = body.model_fields_set
    if not fields:
        raise ApiError(422, 422, "至少修改一个字段")
    provider = binding.__dict__.get("provider")
    if not isinstance(provider, ModelProvider):
        provider = await session.get(ModelProvider, binding.provider_id)
    if provider is None:
        raise not_found("外部模型供应商不存在")
    protocol = binding.protocol
    if "protocol" in fields:
        if body.protocol is None:
            raise ApiError(422, 422, "protocol 不能为空")
        protocol = body.protocol
    allowed = list(binding.allowed_models or [])
    if "allowed_models" in fields:
        if body.allowed_models is None:
            raise ApiError(422, 422, "allowed_models 不能为空")
        allowed = body.allowed_models
    is_active = binding.is_active
    if "is_active" in fields:
        if body.is_active is None:
            raise ApiError(422, 422, "is_active 不能为空")
        is_active = body.is_active
    chosen, models = await _validate_binding(session, relay, provider, protocol, allowed)
    before = {
        "protocol": binding.protocol,
        "allowed_models": list(binding.allowed_models or []),
        "is_active": binding.is_active,
    }
    binding.protocol = chosen
    binding.allowed_models = models
    binding.is_active = is_active
    binding.provider = provider
    await session.flush()
    await sync_external_only_health(session, [relay])
    after = {
        "protocol": binding.protocol,
        "allowed_models": list(binding.allowed_models or []),
        "is_active": binding.is_active,
    }
    await record_audit(
        session,
        action="relay.provider_binding.update",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="relay_provider_binding",
        target_id=str(binding.id),
        diff=diff_dict(before, after),
        ip=client_ip(request),
    )
    await session.commit()
    loaded = await load_binding_by_id(session, binding.id)
    assert loaded is not None
    return {"code": 0, "data": _binding_out(relay, loaded)}


@router.delete("/{relay_id}/provider-bindings/{binding_id}")
async def delete_binding(
    relay_id: uuid.UUID,
    binding_id: uuid.UUID,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    relay = await load_relay(session, relay_id)
    binding = await load_binding_by_id(session, binding_id)
    if binding is None or binding.relay_server_id != relay.id:
        raise not_found("绑定不存在")
    snapshot = {
        "relay_server_id": str(binding.relay_server_id),
        "provider_id": str(binding.provider_id),
        "protocol": binding.protocol,
        "allowed_models": list(binding.allowed_models or []),
        "is_active": binding.is_active,
    }
    await session.delete(binding)
    await session.flush()
    await sync_external_only_health(session, [relay])
    await record_audit(
        session,
        action="relay.provider_binding.delete",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="relay_provider_binding",
        target_id=str(binding_id),
        diff=diff_dict(snapshot, {}),
        ip=client_ip(request),
    )
    await session.commit()
    return {"code": 0, "data": None}


@router.put("/{relay_id}/subscription-models")
async def set_subscription_models(
    relay_id: uuid.UUID,
    body: SubscriptionModelsIn,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    relay = await load_relay(session, relay_id)
    before = relay.allow_subscription_models is not False
    relay.allow_subscription_models = body.allow_subscription_models
    await session.flush()
    await record_audit(
        session,
        action="relay.subscription_models.update",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="relay_server",
        target_id=str(relay.id),
        diff=diff_dict(
            {"allow_subscription_models": before},
            {"allow_subscription_models": body.allow_subscription_models},
        ),
        ip=client_ip(request),
    )
    await session.commit()
    return {"code": 0, "data": await _one_out(session, relay)}
