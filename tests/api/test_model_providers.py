"""外部模型供应商管理 API、实例绑定、心跳与对话下发配置的集成测试。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.api.routers import model_providers as model_providers_router
from coreman.core.db.models import (
    AuditLog,
    ModelProvider,
    RelayProviderBinding,
    RelayServer,
    RuntimeNode,
)
from coreman.core.errors import VERSION_CONFLICT
from coreman.core.relay import custom_providers
from coreman.core.relay.client import ChatRequest
from coreman.core.relay.custom_providers import (
    ExternalProviderUnavailable,
    decrypt_api_key,
    decrypt_extra_headers,
    load_bindings_for_relay,
    resolve_provider_config,
)
from tests.api.conftest import login_as
from tests.api.test_runtime_nodes import enrollment
from tests.fakes.runtime_node import add_node, add_node_relay

BASE = "/api/admin/model-providers"


def provider_payload(slug: str = "gw") -> dict:
    return {
        "slug": slug,
        "display_name": "测试网关",
        "endpoints": {
            "anthropic": "https://gw.example.com/anthropic",
            "openai_responses": "https://gw.example.com/v1",
            "openai_chat": "https://gw.example.com/v1",
        },
        "api_key": "sk-secret-123456",
        "extra_headers": {"X-Tenant": "tenant-a"},
        "models": [
            {
                "id": "claude-sonnet-4-6",
                "display_name": "Sonnet 4.6",
                "supports_xhigh": False,
                "supports_max": True,
            },
            {
                "id": "claude-opus-4-6",
                "display_name": "Opus 4.6",
                "supports_xhigh": False,
                "supports_max": True,
            },
            {
                "id": "gpt-5.4",
                "display_name": "GPT 5.4",
                "supports_xhigh": True,
                "supports_max": False,
            },
        ],
    }


async def _create_provider(client: httpx.AsyncClient, slug: str = "gw") -> dict:
    response = await client.post(BASE, json=provider_payload(slug))
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def _custom_relay(
    session: AsyncSession,
    provider: str = "opencode",
    *,
    login: str = "ready",
    custom_provider_v1: bool = True,
    assistant_pool: bool = False,
    extra_caps: dict | None = None,
) -> tuple[RuntimeNode, RelayServer]:
    cap = {"installed": True, "login": login}
    if custom_provider_v1:
        cap["custom_provider_v1"] = True
    if extra_caps:
        cap.update(extra_caps)
    node = await add_node(
        session,
        name=f"node-{provider}-{uuid.uuid4().hex[:4]}",
        capabilities={provider: cap},
    )
    relay = await add_node_relay(
        session, node=node, provider=provider, assistant_pool=assistant_pool
    )
    await session.commit()
    return node, relay


async def test_provider_crud_masks_secrets_and_audits(
    client: httpx.AsyncClient, db_session: AsyncSession, app
) -> None:
    await login_as(client, db_session, role="member")
    assert (await client.get(BASE)).status_code == 403
    assert (await client.post(BASE, json=provider_payload())).status_code == 403

    await login_as(client, db_session, role="ai_committee")
    created = await _create_provider(client)
    raw_created = json.dumps(created, ensure_ascii=False)
    assert "api_key" not in created
    assert created["api_key_masked"] == "sk••••56"
    assert "sk-secret-123456" not in raw_created
    assert created["extra_headers"] == {"X-Tenant": "te••••-a"}
    assert "tenant-a" not in raw_created
    assert created["version"] == 1

    # 列表也绝不返回明文密钥。
    listed = await client.get(BASE)
    assert listed.status_code == 200
    assert "sk-secret-123456" not in listed.text
    assert "tenant-a" not in listed.text
    assert [row["slug"] for row in listed.json()["data"]] == ["gw"]

    # 更新显示名而不改密钥：密文保持不变。
    row = await db_session.scalar(select(ModelProvider).where(ModelProvider.slug == "gw"))
    assert row is not None
    old_key_enc = row.api_key_enc
    patched = await client.patch(f"{BASE}/{row.id}", json={"display_name": "新名字"})
    assert patched.status_code == 200, patched.text
    await db_session.refresh(row)
    assert row.display_name == "新名字" and row.api_key_enc == old_key_enc

    # 传入脱敏值表示未修改；传入新明文才轮换。
    masked = await client.patch(f"{BASE}/{row.id}", json={"api_key": created["api_key_masked"]})
    assert masked.status_code == 200, masked.text
    await db_session.refresh(row)
    assert decrypt_api_key(app.state.cipher, row.api_key_enc) == "sk-secret-123456"
    rotated = await client.patch(f"{BASE}/{row.id}", json={"api_key": "sk-new-key-999999"})
    assert rotated.status_code == 200, rotated.text
    await db_session.refresh(row)
    assert decrypt_api_key(app.state.cipher, row.api_key_enc) == "sk-new-key-999999"
    assert "sk-new-key-999999" not in rotated.text

    # extra_headers 脱敏值保留旧值，null 清空。
    kept = await client.patch(f"{BASE}/{row.id}", json={"extra_headers": {"X-Tenant": "te••••-a"}})
    assert kept.status_code == 200, kept.text
    await db_session.refresh(row)
    assert row.extra_headers_enc is not None
    cleared = await client.patch(f"{BASE}/{row.id}", json={"extra_headers": None})
    assert cleared.status_code == 200, cleared.text
    await db_session.refresh(row)
    assert row.extra_headers_enc is None and cleared.json()["data"]["has_extra_headers"] is False

    # slug 冲突 409；改名后列表按新 slug。
    second = await _create_provider(client, "gw2")
    conflict = await client.patch(f"{BASE}/{row.id}", json={"slug": "gw2"})
    assert conflict.status_code == 409, conflict.text

    # 有绑定时不能删除供应商或改 slug。
    _, relay = await _custom_relay(db_session)
    binding = await client.post(
        f"/api/admin/relay-servers/{relay.id}/provider-bindings",
        json={"provider_id": created["id"], "allowed_models": ["claude-sonnet-4-6"]},
    )
    assert binding.status_code == 201, binding.text
    assert (await client.delete(f"{BASE}/{row.id}")).status_code == 409
    assert (await client.delete(f"{BASE}/{second['id']}")).status_code == 200

    # 审计日志存在且密钥字段全部脱敏。
    actions = set((await db_session.scalars(select(AuditLog.action))).all())
    assert {"model_provider.create", "model_provider.update", "model_provider.delete"} <= actions
    logs = (await db_session.scalars(select(AuditLog))).all()
    serialized = json.dumps([log.diff for log in logs], ensure_ascii=False, default=str)
    assert "sk-secret-123456" not in serialized and "sk-new-key-999999" not in serialized
    assert "tenant-a" not in serialized


async def test_provider_validation_errors(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="platform_admin")
    bad_cases = [
        {"slug": "Bad Slug"},
        {"endpoints": {"anthropic": "ftp://gw.example.com"}},
        {"endpoints": {"unknown": "https://gw.example.com"}},
        {"api_key": "sk••••56"},
        {"extra_headers": {"X-Tenant": "te••••-a"}},
        {"models": [{"id": "m1"}, {"id": "m1"}]},
    ]
    for patch in bad_cases:
        body = {**provider_payload(), **patch}
        response = await client.post(BASE, json=body)
        assert response.status_code == 422, (patch, response.text)
    await _create_provider(client)
    assert (await client.post(BASE, json=provider_payload())).status_code == 409


async def test_provider_connectivity_probe(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login_as(client, db_session, role="platform_admin")

    async def fake_addresses(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(custom_providers, "_probe_addresses", fake_addresses)
    provider = await _create_provider(client)
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "ok"})

    monkeypatch.setattr(
        custom_providers,
        "_http_client",
        lambda timeout=10.0: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    result = await client.post(
        f"{BASE}/{provider['id']}/test",
        json={"protocol": "anthropic", "model_id": "claude-sonnet-4-6"},
    )
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    assert data["ok"] is True and data["status_code"] == 200
    assert captured["url"] == "https://gw.example.com/anthropic/v1/messages"
    assert captured["headers"]["x-api-key"] == "sk-secret-123456"
    assert captured["headers"]["x-tenant"] == "tenant-a"
    assert captured["body"]["model"] == "claude-sonnet-4-6"
    assert "sk-secret-123456" not in result.text
    assert await db_session.scalar(
        select(AuditLog.id).where(AuditLog.action == "model_provider.test").limit(1)
    )

    # 上游报错时返回 ok=false，并抹掉响应体里可能回显的密钥。
    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="bad key sk-secret-123456")

    monkeypatch.setattr(
        custom_providers,
        "_http_client",
        lambda timeout=10.0: httpx.AsyncClient(transport=httpx.MockTransport(failing)),
    )
    failed = await client.post(f"{BASE}/{provider['id']}/test", json={"protocol": "openai_chat"})
    assert failed.status_code == 200, failed.text
    failed_data = failed.json()["data"]
    assert failed_data["ok"] is False and failed_data["status_code"] == 401
    assert "sk-secret-123456" not in failed_data["message"] and "***" in failed_data["message"]

    bad = await client.post(
        f"{BASE}/{provider['id']}/test",
        json={"protocol": "anthropic", "model_id": "not-registered"},
    )
    assert bad.status_code == 422, bad.text


async def test_bindings_crud_relay_view_and_subscription_switch(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="platform_admin")
    provider = await _create_provider(client)
    _, relay = await _custom_relay(db_session)
    base = f"/api/admin/relay-servers/{relay.id}/provider-bindings"

    # 非管理员不能管理绑定。
    await login_as(client, db_session, role="member")
    assert (await client.get(base)).status_code == 403
    await login_as(client, db_session, role="platform_admin")

    created = await client.post(
        base,
        json={
            "provider_id": provider["id"],
            "allowed_models": ["claude-sonnet-4-6"],
        },
    )
    assert created.status_code == 201, created.text
    binding = created.json()["data"]
    assert binding["protocol"] == "openai_chat"
    assert binding["provider_slug"] == "gw"
    assert binding["effective_models"] == ["opencode/ext/gw/claude-sonnet-4-6"]
    assert binding["is_active"] is True
    assert "sk-secret" not in created.text

    duplicate = await client.post(
        base,
        json={"provider_id": provider["id"], "allowed_models": ["claude-opus-4-6"]},
    )
    assert duplicate.status_code == 409

    # 实例列表同步返回绑定摘要、有效模型与默认模型。
    items = (await client.get("/api/admin/relay-servers")).json()["data"]["items"]
    item = next(x for x in items if x["id"] == str(relay.id))
    assert item["allow_subscription_models"] is True
    assert "opencode/ext/gw/claude-sonnet-4-6" in item["effective_models"]
    assert item["default_model"] == "opencode/opencode-go/kimi-k3"
    assert item["provider_bindings"][0]["provider_slug"] == "gw"
    assert item["provider_bindings"][0]["effective_models"] == ["opencode/ext/gw/claude-sonnet-4-6"]
    models = (await client.get(f"/api/admin/relay-servers/{relay.id}/models")).json()["data"]
    assert models["allow_subscription_models"] is True
    assert "opencode/ext/gw/claude-sonnet-4-6" in models["models"]

    # 更新放行模型与启停。
    patched = await client.patch(
        f"{base}/{binding['id']}",
        json={"allowed_models": ["claude-opus-4-6"], "is_active": False},
    )
    assert patched.status_code == 200, patched.text
    updated = patched.json()["data"]
    assert updated["allowed_models"] == ["claude-opus-4-6"]
    assert updated["effective_models"] == []
    assert updated["is_active"] is False

    # 关闭订阅模型开关后只暴露启用的外部模型；再启用绑定，默认模型落到外部模型。
    toggled = await client.put(
        f"/api/admin/relay-servers/{relay.id}/subscription-models",
        json={"allow_subscription_models": False},
    )
    assert toggled.status_code == 200, toggled.text
    assert toggled.json()["data"]["allow_subscription_models"] is False
    await client.patch(f"{base}/{binding['id']}", json={"is_active": True})
    item = next(
        x
        for x in (await client.get("/api/admin/relay-servers")).json()["data"]["items"]
        if x["id"] == str(relay.id)
    )
    assert item["effective_models"] == ["opencode/ext/gw/claude-opus-4-6"]
    assert item["default_model"] == "opencode/ext/gw/claude-opus-4-6"

    deleted = await client.delete(f"{base}/{binding['id']}")
    assert deleted.status_code == 200, deleted.text
    assert (await client.get(base)).json()["data"] == []
    assert await db_session.scalar(
        select(AuditLog.id).where(AuditLog.action == "relay.provider_binding.create").limit(1)
    )
    assert await db_session.scalar(
        select(AuditLog.id).where(AuditLog.action == "relay.subscription_models.update").limit(1)
    )


async def test_binding_compatibility_and_prohibitions(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="platform_admin")
    provider = await _create_provider(client)
    # 当前仅 OpenCode 开放外部模型供应商：claude / codex / antigravity 一律拒绝。
    for unsupported in ("claude", "codex", "antigravity"):
        _, relay = await _custom_relay(db_session, unsupported)
        rejected = await client.post(
            f"/api/admin/relay-servers/{relay.id}/provider-bindings",
            json={"provider_id": provider["id"], "allowed_models": ["claude-sonnet-4-6"]},
        )
        assert rejected.status_code == 422, (unsupported, rejected.text)

    # opencode 三种协议都支持，默认 openai_chat，可切换 anthropic。
    _, opencode_relay = await _custom_relay(db_session, "opencode")
    opencode_base = f"/api/admin/relay-servers/{opencode_relay.id}/provider-bindings"
    unknown_model = await client.post(
        opencode_base,
        json={"provider_id": provider["id"], "allowed_models": ["not-logged"]},
    )
    assert unknown_model.status_code == 422
    empty_models = await client.post(
        opencode_base, json={"provider_id": provider["id"], "allowed_models": []}
    )
    assert empty_models.status_code == 422
    opencode = await client.post(
        opencode_base,
        json={"provider_id": provider["id"], "allowed_models": ["gpt-5.4"]},
    )
    assert opencode.status_code == 201, opencode.text
    assert opencode.json()["data"]["protocol"] == "openai_chat"
    switched = await client.patch(
        f"{opencode_base}/{opencode.json()['data']['id']}",
        json={"protocol": "anthropic"},
    )
    assert switched.status_code == 200 and switched.json()["data"]["protocol"] == "anthropic"
    responses = await client.patch(
        f"{opencode_base}/{opencode.json()['data']['id']}",
        json={"protocol": "openai_responses"},
    )
    assert responses.status_code == 200 and responses.json()["data"]["protocol"] == "openai_responses"

    # 个人助理池 / 助理专用节点禁止绑定。
    _, pool_relay = await _custom_relay(db_session, assistant_pool=True)
    pooled = await client.post(
        f"/api/admin/relay-servers/{pool_relay.id}/provider-bindings",
        json={"provider_id": provider["id"], "allowed_models": ["claude-sonnet-4-6"]},
    )
    assert pooled.status_code == 422
    _, sandbox_relay = await _custom_relay(
        db_session, extra_caps={"assistant_sandbox_v1": True}
    )
    sandboxed = await client.post(
        f"/api/admin/relay-servers/{sandbox_relay.id}/provider-bindings",
        json={"provider_id": provider["id"], "allowed_models": ["claude-sonnet-4-6"]},
    )
    assert sandboxed.status_code == 422

    # 旧节点未声明 custom_provider_v1 时拒绝绑定。
    _, old_relay = await _custom_relay(db_session, custom_provider_v1=False)
    old = await client.post(
        f"/api/admin/relay-servers/{old_relay.id}/provider-bindings",
        json={"provider_id": provider["id"], "allowed_models": ["claude-sonnet-4-6"]},
    )
    assert old.status_code == 422, old.text


async def test_heartbeat_pure_external_node_is_not_auth_fail_and_keeps_bindings(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    beat = {
        "version": "test",
        "service_status": "foreground",
        "claude": {"installed": True, "login": "ready"},
        "codex": {},
        "opencode": {"installed": True, "login": "required", "custom_provider_v1": True},
    }
    heartbeat = await client.post("/api/runtime/heartbeat", headers=headers, json=beat)
    assert heartbeat.status_code == 200, heartbeat.text
    relay = await db_session.scalar(
        select(RelayServer).where(
            RelayServer.runtime_node_id == node_id, RelayServer.model_provider == "opencode"
        )
    )
    assert relay is not None
    await db_session.refresh(relay)
    assert relay.health_status == "auth_fail"

    provider = await _create_provider(client)
    created = await client.post(
        f"/api/admin/relay-servers/{relay.id}/provider-bindings",
        json={"provider_id": provider["id"], "allowed_models": ["claude-sonnet-4-6"]},
    )
    assert created.status_code == 201, created.text
    binding_id = created.json()["data"]["id"]

    # 再次心跳：不再标 auth_fail，且绑定表不被心跳覆写。
    heartbeat = await client.post("/api/runtime/heartbeat", headers=headers, json=beat)
    assert heartbeat.status_code == 200, heartbeat.text
    relay = await db_session.get(RelayServer, relay.id, populate_existing=True)
    assert relay.health_status != "auth_fail"
    bindings = await load_bindings_for_relay(db_session, relay.id)
    assert [str(b.id) for b in bindings] == [binding_id]
    assert bindings[0].allowed_models == ["claude-sonnet-4-6"]
    assert bindings[0].protocol == "openai_chat"

    item = next(
        x
        for x in (await client.get("/api/admin/relay-servers")).json()["data"]["items"]
        if x["id"] == str(relay.id)
    )
    assert item["unavailable_reason"] is None
    # 未登录订阅时仅暴露外部模型，不暴露订阅模型。
    assert item["effective_models"] == ["opencode/ext/gw/claude-sonnet-4-6"]
    assert item["default_model"] == "opencode/ext/gw/claude-sonnet-4-6"
    assert "opencode/glm-5.4" not in item["effective_models"]

    # 降级回旧节点（不再声明 custom_provider_v1）后不再放行外部模型，恢复 auth_fail。
    old_beat = {
        **beat,
        "opencode": {"installed": True, "login": "required"},
    }
    heartbeat = await client.post("/api/runtime/heartbeat", headers=headers, json=old_beat)
    assert heartbeat.status_code == 200, heartbeat.text
    relay = await db_session.get(RelayServer, relay.id, populate_existing=True)
    assert relay.health_status == "auth_fail"
    item = next(
        x
        for x in (await client.get("/api/admin/relay-servers")).json()["data"]["items"]
        if x["id"] == str(relay.id)
    )
    assert item["effective_models"] == []
    assert item["unavailable_reason"] == "login_required"


async def test_resolve_provider_config_and_to_body(
    client: httpx.AsyncClient, db_session: AsyncSession, app
) -> None:
    await login_as(client, db_session, role="platform_admin")
    provider = await _create_provider(client)
    _, relay = await _custom_relay(db_session)
    created = await client.post(
        f"/api/admin/relay-servers/{relay.id}/provider-bindings",
        json={"provider_id": provider["id"], "allowed_models": ["claude-sonnet-4-6"]},
    )
    assert created.status_code == 201, created.text
    binding_id = created.json()["data"]["id"]
    model = "opencode/ext/gw/claude-sonnet-4-6"

    config = await resolve_provider_config(db_session, relay, model, app.state.cipher)
    assert config == {
        "slug": "gw",
        "protocol": "openai_chat",
        "base_url": "https://gw.example.com/v1",
        "api_key": "sk-secret-123456",
        "model_id": "claude-sonnet-4-6",
        "allowed_models": ["claude-sonnet-4-6"],
        "extra_headers": {"X-Tenant": "tenant-a"},
    }
    request = ChatRequest(
        model=model,
        system_prompt="s",
        user_content="u",
        working_dir="/w",
        session_id="sid",
        backend="opencode",
        provider_config=config,
    )
    body = request.to_body()
    assert body["model"] == model
    assert body["provider_config"] == config
    # 订阅模型不解析供应商配置。
    assert (
        await resolve_provider_config(db_session, relay, "opencode/glm-5.4", app.state.cipher)
        is None
    )

    # 绑定停用/供应商停用/删除时拒绝。
    await client.patch(
        f"/api/admin/relay-servers/{relay.id}/provider-bindings/{binding_id}",
        json={"is_active": False},
    )
    with pytest.raises(ExternalProviderUnavailable):
        await resolve_provider_config(db_session, relay, model, app.state.cipher)
    await client.patch(
        f"/api/admin/relay-servers/{relay.id}/provider-bindings/{binding_id}",
        json={"is_active": True},
    )
    await client.patch(f"{BASE}/{provider['id']}", json={"is_active": False})
    with pytest.raises(ExternalProviderUnavailable):
        await resolve_provider_config(db_session, relay, model, app.state.cipher)
    await client.patch(f"{BASE}/{provider['id']}", json={"is_active": True})
    # 旧节点（能力降级）派发 ext/ 模型时拒绝，不静默回退订阅。
    node = await db_session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
    node.capabilities = {
        **node.capabilities,
        "opencode": {"installed": True, "login": "ready"},
    }
    await db_session.commit()
    with pytest.raises(ExternalProviderUnavailable):
        await resolve_provider_config(db_session, relay, model, app.state.cipher)

    # 模型不在放行白名单时拒绝。
    node.capabilities = {
        **node.capabilities,
        "opencode": {"installed": True, "login": "ready", "custom_provider_v1": True},
    }
    await db_session.commit()
    with pytest.raises(ExternalProviderUnavailable):
        await resolve_provider_config(
            db_session, relay, "opencode/ext/gw/claude-opus-4-6", app.state.cipher
        )
    assert await db_session.scalar(select(func.count()).select_from(RelayProviderBinding)) == 1


async def test_provider_probe_blocks_metadata_and_allows_private_versioned_paths(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login_as(client, db_session, role="platform_admin")
    meta_payload = provider_payload("meta")
    meta_payload["endpoints"] = {"openai_chat": "http://169.254.169.254/latest/meta-data"}
    created = await client.post(BASE, json=meta_payload)
    assert created.status_code == 201, created.text
    meta_id = created.json()["data"]["id"]

    called: list[str] = []

    def no_client(timeout: float = 10.0) -> httpx.AsyncClient:
        called.append("client")
        raise AssertionError("blocked probe must not create an HTTP client")

    monkeypatch.setattr(custom_providers, "_http_client", no_client)
    blocked = await client.post(
        f"{BASE}/{meta_id}/test", json={"protocol": "openai_chat", "model_id": "gpt-5.4"}
    )
    assert blocked.status_code == 422, blocked.text
    assert called == []

    # RFC1918 私网网关可用；已有 path（/api/paas/v4）时直接拼 /chat/completions。
    private_payload = provider_payload("intranet")
    private_payload["endpoints"] = {"openai_chat": "http://10.0.0.8:8080/api/paas/v4"}
    created = await client.post(BASE, json=private_payload)
    assert created.status_code == 201, created.text
    private_id = created.json()["data"]["id"]
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"id": "ok"})

    monkeypatch.setattr(
        custom_providers,
        "_http_client",
        lambda timeout=10.0: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    ok = await client.post(
        f"{BASE}/{private_id}/test", json={"protocol": "openai_chat", "model_id": "gpt-5.4"}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["ok"] is True
    assert captured["url"] == "http://10.0.0.8:8080/api/paas/v4/chat/completions"


async def test_provider_patch_version_conflict(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await login_as(client, db_session, role="platform_admin")
    created = await _create_provider(client)
    assert created["version"] == 1
    updated = await client.patch(
        f"{BASE}/{created['id']}", json={"display_name": "改名", "version": 1}
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["version"] == 2

    stale = await client.patch(
        f"{BASE}/{created['id']}", json={"display_name": "旧版本", "version": 1}
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["code"] == VERSION_CONFLICT
    row = await db_session.get(ModelProvider, uuid.UUID(created["id"]), populate_existing=True)
    assert row is not None and row.display_name == "改名" and row.version == 2

    # 并发写入触发 SQLAlchemy StaleDataError 时同样转成 409 VERSION_CONFLICT。
    bump_sql = text("UPDATE model_providers SET version = version + 1 WHERE id = :id")

    async def bump_version(session: AsyncSession, provider_id: uuid.UUID) -> list[object]:
        async with db_engine.begin() as conn:
            await conn.execute(bump_sql, {"id": provider_id})
        return []

    monkeypatch.setattr(model_providers_router, "_provider_bindings", bump_version)
    conflict = await client.patch(f"{BASE}/{created['id']}", json={"display_name": "并发修改"})
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == VERSION_CONFLICT


async def test_binding_and_provider_toggle_syncs_external_health_immediately(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="platform_admin")
    provider = await _create_provider(client)
    _, relay = await _custom_relay(db_session, login="required")
    relay.health_status = "auth_fail"
    relay.health_detail = "AI 未安装或未登录"
    await db_session.commit()
    base = f"/api/admin/relay-servers/{relay.id}/provider-bindings"

    async def health(relay_id: uuid.UUID) -> tuple[str, str | None, datetime | None]:
        row = await db_session.get(RelayServer, relay_id, populate_existing=True)
        assert row is not None
        return row.health_status, row.health_detail, row.health_checked_at

    # 新建启用绑定：纯外部节点从 auth_fail 立即恢复 unknown。
    created = await client.post(
        base,
        json={"provider_id": provider["id"], "allowed_models": ["claude-sonnet-4-6"]},
    )
    assert created.status_code == 201, created.text
    binding_id = created.json()["data"]["id"]
    status, detail, checked = await health(relay.id)
    assert status == "unknown" and detail is None and checked is not None

    # 停用绑定 -> auth_fail；再启用 -> unknown。
    patched = await client.patch(f"{base}/{binding_id}", json={"is_active": False})
    assert patched.status_code == 200, patched.text
    status, detail, _ = await health(relay.id)
    assert status == "auth_fail" and detail
    patched = await client.patch(f"{base}/{binding_id}", json={"is_active": True})
    assert patched.status_code == 200, patched.text
    status, detail, _ = await health(relay.id)
    assert status == "unknown" and detail is None

    # 供应商停用/启用即时同步。
    disabled = await client.patch(f"{BASE}/{provider['id']}", json={"is_active": False})
    assert disabled.status_code == 200, disabled.text
    status, detail, _ = await health(relay.id)
    assert status == "auth_fail" and detail
    enabled = await client.patch(f"{BASE}/{provider['id']}", json={"is_active": True})
    assert enabled.status_code == 200, enabled.text
    status, detail, _ = await health(relay.id)
    assert status == "unknown" and detail is None

    # 删除绑定后恢复 auth_fail，实例列表视图同步可见。
    deleted = await client.delete(f"{base}/{binding_id}")
    assert deleted.status_code == 200, deleted.text
    status, detail, _ = await health(relay.id)
    assert status == "auth_fail" and detail
    item = next(
        x
        for x in (await client.get("/api/admin/relay-servers")).json()["data"]["items"]
        if x["id"] == str(relay.id)
    )
    assert item["health_status"] == "auth_fail"

    # 已正常登录的实例不被绑定/供应商启停改写健康状态。
    _, ready = await _custom_relay(db_session, login="ready")
    ready.health_status = "healthy"
    await db_session.commit()
    created = await client.post(
        f"/api/admin/relay-servers/{ready.id}/provider-bindings",
        json={"provider_id": provider["id"], "allowed_models": ["claude-sonnet-4-6"]},
    )
    assert created.status_code == 201, created.text
    await client.patch(f"{BASE}/{provider['id']}", json={"is_active": False})
    status, _, _ = await health(ready.id)
    assert status == "healthy"
    await client.patch(f"{BASE}/{provider['id']}", json={"is_active": True})
    status, _, _ = await health(ready.id)
    assert status == "healthy"


async def test_provider_endpoint_change_requires_reentered_credentials(
    client: httpx.AsyncClient, db_session: AsyncSession, app
) -> None:
    await login_as(client, db_session, role="platform_admin")
    created = await _create_provider(client)
    pid = created["id"]

    # Changing a protocol address must re-enter api_key and custom headers;
    # credentials saved for the old address are never reused.
    missing_key = await client.patch(
        f"{BASE}/{pid}",
        json={
            "endpoints": {
                "anthropic": "https://new-gw.example.com/anthropic",
                "openai_chat": "https://gw.example.com/api/paas/v4",
            },
            "extra_headers": {"X-Tenant": "tenant-b"},
        },
    )
    assert missing_key.status_code == 422, missing_key.text
    assert "api_key" in missing_key.text

    masked_key = await client.patch(
        f"{BASE}/{pid}",
        json={
            "endpoints": {
                "anthropic": "https://new-gw.example.com/anthropic",
                "openai_chat": "https://gw.example.com/api/paas/v4",
            },
            "api_key": created["api_key_masked"],
            "extra_headers": {"X-Tenant": "tenant-b"},
        },
    )
    assert masked_key.status_code == 422, masked_key.text

    missing_headers = await client.patch(
        f"{BASE}/{pid}",
        json={
            "endpoints": {
                "anthropic": "https://new-gw.example.com/anthropic",
                "openai_chat": "https://gw.example.com/api/paas/v4",
            },
            "api_key": "sk-brand-new-999999",
        },
    )
    assert missing_headers.status_code == 422, missing_headers.text
    assert "请求头" in missing_headers.text

    masked_headers = await client.patch(
        f"{BASE}/{pid}",
        json={
            "endpoints": {
                "anthropic": "https://new-gw.example.com/anthropic",
                "openai_chat": "https://gw.example.com/api/paas/v4",
            },
            "api_key": "sk-brand-new-999999",
            "extra_headers": {"X-Tenant": created["extra_headers"]["X-Tenant"]},
        },
    )
    assert masked_headers.status_code == 422, masked_headers.text

    ok = await client.patch(
        f"{BASE}/{pid}",
        json={
            "endpoints": {
                "anthropic": "https://new-gw.example.com/anthropic",
                "openai_chat": "https://gw.example.com/api/paas/v4",
            },
            "api_key": "sk-brand-new-999999",
            "extra_headers": {"X-Tenant": "tenant-b"},
        },
    )
    assert ok.status_code == 200, ok.text
    row = await db_session.scalar(select(ModelProvider).where(ModelProvider.id == uuid.UUID(pid)))
    await db_session.refresh(row)
    assert decrypt_api_key(app.state.cipher, row.api_key_enc) == "sk-brand-new-999999"
    assert row.endpoints["anthropic"] == "https://new-gw.example.com/anthropic"
    assert decrypt_extra_headers(app.state.cipher, row.extra_headers_enc) == {"X-Tenant": "tenant-b"}
