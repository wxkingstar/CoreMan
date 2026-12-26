"""管理员维护外部模型供应商（`/api/admin/model-providers`）。

密钥只写不回显：列表/详情返回脱敏值与 `api_key_masked`，不返回明文 `api_key`；
写操作记审计日志（密钥字段记 `***`）。
"""

from __future__ import annotations

import uuid
from typing import Any, cast

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from coreman.api.deps import client_ip, get_session
from coreman.api.errors import VERSION_CONFLICT, ApiError, not_found
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import diff_dict, record_audit
from coreman.core.bots.secrets import merge_secret_dict
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ModelProvider,
    RelayProviderBinding,
    RelayServer,
    User,
)
from coreman.core.masking import is_masked, mask_secret
from coreman.core.relay.custom_providers import (
    CustomProviderError,
    decrypt_api_key,
    decrypt_extra_headers,
    encrypt_api_key,
    encrypt_extra_headers,
    normalize_models,
    probe_provider,
    sync_external_only_health,
    validate_endpoints,
    validate_extra_headers,
    validate_protocol_for_backend,
    validate_slug,
)

router = APIRouter(
    prefix="/api/admin/model-providers",
    tags=["model-providers"],
    dependencies=[Depends(verify_csrf)],
)
_MANAGERS = require_roles("ai_committee", "platform_admin")
SECRET_FIELDS = ("api_key", "extra_headers")


class ModelEntryIn(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    display_name: str | None = Field(default=None, max_length=200)
    supports_xhigh: bool = False
    supports_max: bool = False


class ProviderIn(BaseModel):
    slug: str = Field(min_length=1, max_length=50)
    display_name: str = Field(min_length=1, max_length=200)
    endpoints: dict[str, str]
    api_key: str = Field(min_length=1, max_length=4000)
    extra_headers: dict[str, str] | None = None
    models: list[ModelEntryIn] = Field(default_factory=list, max_length=500)
    is_active: bool = True


class ProviderPatch(BaseModel):
    slug: str | None = Field(default=None, min_length=1, max_length=50)
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    endpoints: dict[str, str] | None = None
    api_key: str | None = Field(default=None, max_length=4000)
    extra_headers: dict[str, str] | None = None
    models: list[ModelEntryIn] | None = Field(default=None, max_length=500)
    is_active: bool | None = None
    version: int | None = None


class ProviderTestIn(BaseModel):
    protocol: str | None = None
    model_id: str | None = Field(default=None, max_length=200)


def _cipher(request: Request) -> Cipher:
    return cast(Cipher, request.app.state.cipher)


def _decrypt_headers(cipher: Cipher, provider: ModelProvider) -> dict[str, str]:
    try:
        return decrypt_extra_headers(cipher, provider.extra_headers_enc)
    except Exception:  # noqa: BLE001 密文损坏时不拖垮列表展示
        return {}


def provider_plain(cipher: Cipher, provider: ModelProvider) -> dict[str, Any]:
    """用于审计 diff 的解密视图（绝不返回给前端）。"""
    try:
        api_key: str | None = decrypt_api_key(cipher, provider.api_key_enc)
    except Exception:  # noqa: BLE001
        api_key = None
    return {
        "slug": provider.slug,
        "display_name": provider.display_name,
        "endpoints": dict(provider.endpoints or {}),
        "models": list(provider.models or []),
        "api_key": api_key,
        "extra_headers": _decrypt_headers(cipher, provider),
        "is_active": provider.is_active,
    }


def provider_out(cipher: Cipher, provider: ModelProvider) -> dict[str, Any]:
    try:
        api_key_masked = mask_secret(decrypt_api_key(cipher, provider.api_key_enc))
    except Exception:  # noqa: BLE001
        api_key_masked = "••••"
    headers = _decrypt_headers(cipher, provider)
    return {
        "id": str(provider.id),
        "slug": provider.slug,
        "display_name": provider.display_name,
        "endpoints": dict(provider.endpoints or {}),
        "models": list(provider.models or []),
        "api_key_masked": api_key_masked,
        "has_api_key": bool(provider.api_key_enc),
        "extra_headers": {key: mask_secret(value) for key, value in headers.items()},
        "has_extra_headers": bool(headers),
        "is_active": provider.is_active,
        "version": provider.version,
        "created_at": provider.created_at,
        "updated_at": provider.updated_at,
    }


async def _load_provider(session: AsyncSession, provider_id: uuid.UUID) -> ModelProvider:
    provider = await session.get(ModelProvider, provider_id)
    if provider is None:
        raise not_found("外部模型供应商不存在")
    return provider


async def _ensure_slug_free(
    session: AsyncSession, slug: str, *, exclude: uuid.UUID | None = None
) -> None:
    stmt = select(ModelProvider.id).where(ModelProvider.slug == slug)
    if exclude is not None:
        stmt = stmt.where(ModelProvider.id != exclude)
    if await session.scalar(stmt.limit(1)) is not None:
        raise ApiError(409, 409, f"供应商 slug「{slug}」已存在")


async def _provider_bindings(
    session: AsyncSession, provider_id: uuid.UUID
) -> list[tuple[RelayProviderBinding, RelayServer]]:
    rows = await session.execute(
        select(RelayProviderBinding, RelayServer)
        .join(RelayServer, RelayServer.id == RelayProviderBinding.relay_server_id)
        .where(RelayProviderBinding.provider_id == provider_id)
    )
    return [(binding, relay) for binding, relay in rows.all()]


def _check_provider_edit_against_bindings(
    existing: list[tuple[RelayProviderBinding, RelayServer]],
    *,
    slug_changed: bool,
    endpoints: dict[str, str],
    models: list[dict[str, Any]],
) -> None:
    if slug_changed and existing:
        raise ApiError(422, 422, "已有运行时实例绑定该供应商，不能修改 slug")
    known = {str(item.get("id")) for item in models}
    for binding, relay in existing:
        try:
            validate_protocol_for_backend(relay.model_provider, binding.protocol, endpoints)
        except CustomProviderError as exc:
            raise ApiError(422, 422, f"已有绑定不兼容新配置：{exc}") from exc
        missing = [m for m in (binding.allowed_models or []) if m not in known]
        if missing:
            raise ApiError(422, 422, f"已有绑定仍放行已移除的模型：{', '.join(missing)}")


@router.get("")
async def list_providers(
    request: Request,
    _: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    rows = (await session.scalars(select(ModelProvider).order_by(ModelProvider.slug))).all()
    cipher = _cipher(request)
    return {"code": 0, "data": [provider_out(cipher, row) for row in rows]}


@router.post("", status_code=201)
async def create_provider(
    body: ProviderIn,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if is_masked(body.api_key):
        raise ApiError(422, 422, "api_key 不能是脱敏值")
    if body.extra_headers and any(is_masked(v) for v in body.extra_headers.values()):
        raise ApiError(422, 422, "extra_headers 不能包含脱敏值")
    try:
        display_name = body.display_name.strip()
        if not display_name:
            raise CustomProviderError("显示名称不能为空")
        slug = validate_slug(body.slug)
        endpoints = validate_endpoints(body.endpoints)
        models = normalize_models([m.model_dump() for m in body.models])
        headers = validate_extra_headers(body.extra_headers)
        api_key_enc = encrypt_api_key(_cipher(request), body.api_key)
        headers_enc = encrypt_extra_headers(_cipher(request), headers)
    except CustomProviderError as exc:
        raise ApiError(422, 422, str(exc)) from exc
    await _ensure_slug_free(session, slug)
    provider = ModelProvider(
        slug=slug,
        display_name=display_name,
        endpoints=endpoints,
        api_key_enc=api_key_enc,
        extra_headers_enc=headers_enc,
        models=models,
        is_active=body.is_active,
    )
    session.add(provider)
    await session.flush()
    after = provider_plain(_cipher(request), provider)
    await record_audit(
        session,
        action="model_provider.create",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="model_provider",
        target_id=str(provider.id),
        diff=diff_dict({}, after, SECRET_FIELDS),
        ip=client_ip(request),
    )
    await session.commit()
    await session.refresh(provider)
    return {"code": 0, "data": provider_out(_cipher(request), provider)}


@router.get("/{provider_id}")
async def get_provider(
    provider_id: uuid.UUID,
    request: Request,
    _: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    provider = await _load_provider(session, provider_id)
    return {"code": 0, "data": provider_out(_cipher(request), provider)}


@router.patch("/{provider_id}")
async def update_provider(
    provider_id: uuid.UUID,
    body: ProviderPatch,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    provider = await _load_provider(session, provider_id)
    if body.version is not None and body.version != provider.version:
        raise ApiError(409, VERSION_CONFLICT, "记录已被他人修改，请刷新后重试")
    fields = body.model_fields_set - {"version"}
    if not fields:
        raise ApiError(422, 422, "至少修改一个字段")
    old_active = provider.is_active
    cipher = _cipher(request)
    before = provider_plain(cipher, provider)
    existing = await _provider_bindings(session, provider.id)

    try:
        new_slug = provider.slug
        if "slug" in fields:
            if body.slug is None:
                raise CustomProviderError("slug 不能为空")
            new_slug = validate_slug(body.slug)
            await _ensure_slug_free(session, new_slug, exclude=provider.id)
        new_display = provider.display_name
        if "display_name" in fields:
            if body.display_name is None or not body.display_name.strip():
                raise CustomProviderError("显示名称不能为空")
            new_display = body.display_name.strip()
        old_endpoints = dict(provider.endpoints or {})
        new_endpoints = old_endpoints
        if "endpoints" in fields:
            if body.endpoints is None:
                raise CustomProviderError("endpoints 不能为空")
            new_endpoints = validate_endpoints(body.endpoints)
        endpoints_changed = new_endpoints != old_endpoints
        new_models = list(provider.models or [])
        if "models" in fields:
            if body.models is None:
                raise CustomProviderError("models 不能为空")
            new_models = normalize_models([m.model_dump() for m in body.models])
        _check_provider_edit_against_bindings(
            existing,
            slug_changed=new_slug != provider.slug,
            endpoints=new_endpoints,
            models=new_models,
        )
        new_headers_enc = provider.extra_headers_enc
        if "extra_headers" in fields:
            if body.extra_headers is None:
                if endpoints_changed and _decrypt_headers(cipher, provider):
                    raise CustomProviderError("修改协议地址后必须重新填写自定义请求头")
                new_headers_enc = None
            else:
                if endpoints_changed and any(is_masked(v) for v in body.extra_headers.values()):
                    raise CustomProviderError("修改协议地址后必须重新填写自定义请求头，不能沿用脱敏值")
                if endpoints_changed:
                    # New address: never merge credentials saved for the old one.
                    headers = validate_extra_headers(dict(body.extra_headers))
                    new_headers_enc = encrypt_extra_headers(cipher, headers)
                else:
                    current_headers = _decrypt_headers(cipher, provider)
                    try:
                        merged = merge_secret_dict(current_headers, dict(body.extra_headers))
                    except ValueError as exc:
                        raise CustomProviderError(str(exc)) from exc
                    new_headers_enc = encrypt_extra_headers(cipher, merged)
        new_key_enc = provider.api_key_enc
        if endpoints_changed:
            # A changed endpoint must not receive the credential saved for the
            # old one: require the operator to re-enter the API key.
            if "api_key" not in fields or body.api_key is None or not body.api_key:
                raise CustomProviderError("修改协议地址后必须重新填写 api_key")
            if is_masked(body.api_key):
                raise CustomProviderError("修改协议地址后必须重新填写 api_key，不能沿用脱敏值")
            if "extra_headers" not in fields:
                raise CustomProviderError("修改协议地址后必须重新填写自定义请求头")
            new_key_enc = encrypt_api_key(cipher, body.api_key)
        elif "api_key" in fields and body.api_key is not None:
            if not body.api_key:
                raise CustomProviderError("api_key 不能为空")
            if not is_masked(body.api_key):
                new_key_enc = encrypt_api_key(cipher, body.api_key)
    except CustomProviderError as exc:
        raise ApiError(422, 422, str(exc)) from exc

    provider.slug = new_slug
    provider.display_name = new_display
    provider.endpoints = new_endpoints
    provider.models = new_models
    provider.extra_headers_enc = new_headers_enc
    provider.api_key_enc = new_key_enc
    if "is_active" in fields:
        if body.is_active is None:
            raise ApiError(422, 422, "is_active 不能为空")
        provider.is_active = body.is_active
    try:
        await session.flush()
        if provider.is_active != old_active:
            await sync_external_only_health(session, [relay for _, relay in existing])
        after = provider_plain(cipher, provider)
        await record_audit(
            session,
            action="model_provider.update",
            actor_id=actor.id,
            actor_login=actor.login_name,
            target_type="model_provider",
            target_id=str(provider.id),
            diff=diff_dict(before, after, SECRET_FIELDS),
            ip=client_ip(request),
        )
        await session.commit()
    except StaleDataError as exc:
        await session.rollback()
        raise ApiError(409, VERSION_CONFLICT, "记录已被他人修改，请刷新后重试") from exc
    await session.refresh(provider)
    return {"code": 0, "data": provider_out(cipher, provider)}


@router.delete("/{provider_id}")
async def delete_provider(
    provider_id: uuid.UUID,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    provider = await _load_provider(session, provider_id)
    bound = await session.scalar(
        select(RelayProviderBinding.id)
        .where(RelayProviderBinding.provider_id == provider.id)
        .limit(1)
    )
    if bound is not None:
        raise ApiError(409, 409, "仍有运行时实例绑定该供应商，请先解除绑定")
    snapshot = provider_plain(_cipher(request), provider)
    await session.delete(provider)
    await record_audit(
        session,
        action="model_provider.delete",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="model_provider",
        target_id=str(provider_id),
        diff=diff_dict(snapshot, {}, SECRET_FIELDS),
        ip=client_ip(request),
    )
    await session.commit()
    return {"code": 0, "data": None}


@router.post("/{provider_id}/test")
async def test_provider(
    provider_id: uuid.UUID,
    request: Request,
    body: ProviderTestIn | None = None,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    provider = await _load_provider(session, provider_id)
    payload = body or ProviderTestIn()
    try:
        result = await probe_provider(
            _cipher(request),
            provider,
            protocol=payload.protocol,
            model_id=payload.model_id,
        )
    except CustomProviderError as exc:
        raise ApiError(422, 422, str(exc)) from exc
    await record_audit(
        session,
        action="model_provider.test",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="model_provider",
        target_id=str(provider.id),
        diff={
            "ok": [None, result["ok"]],
            "protocol": [None, result["protocol"]],
            "model_id": [None, result["model_id"]],
            "status_code": [None, result["status_code"]],
        },
        ip=client_ip(request),
    )
    await session.commit()
    return {"code": 0, "data": result}
