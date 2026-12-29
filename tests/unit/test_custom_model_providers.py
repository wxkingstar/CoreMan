"""外部模型供应商核心逻辑单测：校验、加解密、模型命名与有效模型集。"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime

import httpx
import pytest

from coreman.core.bots.rebalance import usable_relay
from coreman.core.bots.relay_policy import backend_unavailable_reason
from coreman.core.crypto import Cipher, DecryptError
from coreman.core.db.models import (
    ModelCatalog,
    ModelProvider,
    RelayProviderBinding,
    RelayServer,
    RuntimeNode,
)
from coreman.core.relay import custom_providers
from coreman.core.relay.client import ChatRequest
from coreman.core.relay.custom_providers import (
    API_KEY_AAD,
    EXTRA_HEADERS_AAD,
    CustomProviderError,
    ExternalProviderUnavailable,
    choose_protocol,
    decrypt_api_key,
    decrypt_extra_headers,
    encrypt_api_key,
    encrypt_extra_headers,
    is_ext_model,
    make_ext_model,
    normalize_models,
    parse_ext_model,
    probe_provider,
    validate_allowed_models,
    validate_endpoints,
    validate_extra_headers,
    validate_probe_target,
    validate_protocol_for_backend,
    validate_slug,
)
from coreman.core.relay.custom_providers import test_target_url as probe_target_url
from coreman.core.relay.labels import signed_in
from coreman.core.relay.models import (
    effective_models,
    fit_effort,
    relay_default_model,
    supports_effort,
)

CATALOG = [
    ModelCatalog(
        provider="opencode",
        model="opencode/glm-5.4",
        is_default=True,
        retired=False,
        supports_xhigh=True,
        supports_max=True,
        sort_order=100,
    ),
    ModelCatalog(
        provider="opencode",
        model="opencode/glm-5.3-flash",
        is_default=False,
        retired=False,
        supports_xhigh=False,
        supports_max=False,
        sort_order=50,
    ),
]


def _provider(**overrides: object) -> ModelProvider:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "slug": "gw",
        "display_name": "Gateway",
        "endpoints": {
            "anthropic": "https://gw.example.com/anthropic",
            "openai_responses": "https://gw.example.com/v1",
            "openai_chat": "https://gw.example.com/v1",
        },
        "api_key_enc": "x",
        "models": [
            {
                "id": "claude-sonnet-4-6",
                "display_name": "Sonnet 4.6",
            },
            {
                "id": "gpt-5.4",
                "display_name": None,
            },
        ],
        "is_active": True,
    }
    values.update(overrides)
    return ModelProvider(**values)


def _binding(provider: ModelProvider, **overrides: object) -> RelayProviderBinding:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "relay_server_id": uuid.uuid4(),
        "provider_id": provider.id,
        "protocol": "openai_chat",
        "allowed_models": ["claude-sonnet-4-6"],
        "is_active": True,
        "provider": provider,
    }
    values.update(overrides)
    return RelayProviderBinding(**values)


def _relay(**overrides: object) -> RelayServer:
    values: dict[str, object] = {
        "name": "r",
        "model_provider": "opencode",
        "supported_models_mode": "inherit",
        "allow_subscription_models": True,
    }
    values.update(overrides)
    return RelayServer(**values)


def _node(capabilities: dict, **overrides: object) -> RuntimeNode:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "name": "node",
        "token_hash": "x",
        "workspace_root": "/data",
        "hostname": "h",
        "username": "u",
        "platform": "linux",
        "architecture": "amd64",
        "environment": "host",
        "version": "1",
        "capabilities": capabilities,
    }
    values.update(overrides)
    return RuntimeNode(**values)


def test_slug_and_endpoint_validation() -> None:
    assert validate_slug("newapi-prod") == "newapi-prod"
    for bad in ("", "UPPER", "-bad", "a.b", "a" * 51, "中文"):
        with pytest.raises(CustomProviderError):
            validate_slug(bad)
    assert validate_endpoints(
        {"anthropic": "https://gw.example.com", "openai_chat": "http://127.0.0.1:8080/v1"}
    ) == {
        "anthropic": "https://gw.example.com",
        "openai_chat": "http://127.0.0.1:8080/v1",
    }
    with pytest.raises(CustomProviderError):
        validate_endpoints({})
    with pytest.raises(CustomProviderError):
        validate_endpoints({"unknown": "https://gw.example.com"})
    for bad_url in (
        "ftp://gw.example.com",
        "file:///etc/passwd",
        "gw.example.com",
        "https://",
        "https://gw.example.com/a b",
    ):
        with pytest.raises(CustomProviderError):
            validate_endpoints({"anthropic": bad_url})


def test_protocol_compatibility_and_default_order() -> None:
    endpoints = {
        "anthropic": "https://gw.example.com/anthropic",
        "openai_responses": "https://gw.example.com/v1",
        "openai_chat": "https://gw.example.com/v1",
    }
    assert choose_protocol("opencode", endpoints) == "openai_chat"
    assert choose_protocol("opencode", endpoints, "anthropic") == "anthropic"
    assert choose_protocol("opencode", endpoints, "openai_responses") == "openai_responses"
    for backend, protocol in (
        ("claude", "anthropic"),
        ("codex", "openai_responses"),
        ("opencode", "bogus"),
        ("antigravity", "anthropic"),
    ):
        with pytest.raises(CustomProviderError):
            validate_protocol_for_backend(backend, protocol, endpoints)
    for backend in ("claude", "codex", "antigravity"):
        with pytest.raises(CustomProviderError):
            choose_protocol(backend, endpoints)


def test_model_normalization_and_allowed_subset() -> None:
    models = normalize_models(
        [
            {
                "id": " m1 ",
                "display_name": "Model 1",
            }
        ]
    )
    assert models == [
        {
            "id": "m1",
            "display_name": "Model 1",
        }
    ]
    with pytest.raises(CustomProviderError):
        normalize_models([{"id": "m1"}, {"id": "m1"}])
    with pytest.raises(CustomProviderError):
        normalize_models([{"id": ""}])
    provider = _provider()
    assert validate_allowed_models(
        ["claude-sonnet-4-6", "claude-sonnet-4-6", "gpt-5.4"], provider
    ) == ["claude-sonnet-4-6", "gpt-5.4"]
    with pytest.raises(CustomProviderError):
        validate_allowed_models([], provider)
    with pytest.raises(CustomProviderError):
        validate_allowed_models(["unknown"], provider)


def test_extra_headers_and_encryption_use_independent_aad() -> None:
    assert validate_extra_headers({"X-Tenant": "a"}) == {"X-Tenant": "a"}
    with pytest.raises(CustomProviderError):
        validate_extra_headers({"Bad Header": "a"})
    with pytest.raises(CustomProviderError):
        validate_extra_headers({"X": "a\r\nb"})

    cipher = Cipher(base64.b64decode(base64.b64encode(b"k" * 32)))
    token = encrypt_api_key(cipher, "sk-secret")
    assert decrypt_api_key(cipher, token) == "sk-secret"
    with pytest.raises(DecryptError):
        cipher.decrypt(token, "model_providers.other")
    assert API_KEY_AAD != EXTRA_HEADERS_AAD

    headers_enc = encrypt_extra_headers(cipher, {"X-Tenant": "a"})
    assert headers_enc is not None
    assert decrypt_extra_headers(cipher, headers_enc) == {"X-Tenant": "a"}
    assert encrypt_extra_headers(cipher, {}) is None
    with pytest.raises(DecryptError):
        cipher.decrypt(headers_enc, API_KEY_AAD)


def test_external_model_naming_and_parsing() -> None:
    name = make_ext_model("opencode", "my-gw", "glm-5.4")
    assert name == "opencode/ext/my-gw/glm-5.4"
    assert is_ext_model(name)
    assert parse_ext_model(name) == ("opencode", "my-gw", "glm-5.4")
    nested = make_ext_model("opencode", "ds", "deepseek/deepseek-v3")
    assert parse_ext_model(nested) == ("opencode", "ds", "deepseek/deepseek-v3")
    assert not is_ext_model("claude-opus-5-6")
    assert is_ext_model("opencode/ext/only-slug")
    assert parse_ext_model("opencode/ext/only-slug") is None


def test_effective_models_merges_external_and_respects_subscription_switch() -> None:
    provider = _provider()
    binding = _binding(provider)
    relay = _relay()
    ext = "opencode/ext/gw/claude-sonnet-4-6"

    # 订阅与外部共存，外部不进入 inherit 自动继承集，只由显式绑定放行。
    assert effective_models(relay, CATALOG, [binding]) == [
        "opencode/glm-5.4",
        "opencode/glm-5.3-flash",
        ext,
    ]
    # 关闭订阅模型后只剩外部模型。
    relay.allow_subscription_models = False
    assert effective_models(relay, CATALOG, [binding]) == [ext]
    assert relay_default_model(relay, CATALOG, [binding]) == ext
    assert relay_default_model(relay, CATALOG, [binding], include_external=False) is None

    # 停用绑定或供应商后不再暴露。
    binding.is_active = False
    assert effective_models(relay, CATALOG, [binding]) == []
    binding.is_active = True
    provider.is_active = False
    assert effective_models(relay, CATALOG, [binding]) == []
    provider.is_active = True


def test_node_capability_and_login_required_expose_only_external_models() -> None:
    provider = _provider()
    binding = _binding(provider)
    relay = _relay()
    node = _node({"opencode": {"installed": True, "login": "required", "custom_provider_v1": True}})
    ext = "opencode/ext/gw/claude-sonnet-4-6"
    assert effective_models(relay, CATALOG, [binding], node=node) == [ext]
    assert relay_default_model(relay, CATALOG, [binding], node=node) == ext

    # 旧节点没有 custom_provider_v1：既不能暴露外部模型，也不能暴露订阅模型。
    old_node = _node({"opencode": {"installed": True, "login": "required"}})
    assert effective_models(relay, CATALOG, [binding], node=old_node) == []
    assert relay_default_model(relay, CATALOG, [binding], node=old_node) is None

    # 登录完成后订阅模型恢复，外部模型继续存在。
    ready = _node({"opencode": {"installed": True, "login": "ready", "custom_provider_v1": True}})
    assert effective_models(relay, CATALOG, [binding], node=ready) == [
        "opencode/glm-5.4",
        "opencode/glm-5.3-flash",
        ext,
    ]


@pytest.mark.parametrize("cap", [{"installed": True, "login": "required"}, {"installed": False}])
@pytest.mark.parametrize("bindings", [None, []])
def test_without_a_binding_a_signed_out_node_lists_the_same_models(cap, bindings) -> None:
    """没配置外部供应商：节点掉登录或没装，模型集和默认模型都与不看节点时一样。"""
    relay = _relay()
    node = _node({"opencode": {**cap, "custom_provider_v1": True}})
    expected = effective_models(relay, CATALOG)
    assert expected and effective_models(relay, CATALOG, bindings, node=node) == expected
    default = relay_default_model(relay, CATALOG)
    assert relay_default_model(relay, CATALOG, bindings, node=node) == default


def test_external_models_have_no_extended_efforts() -> None:
    model = "opencode/ext/gw/gpt-5.4"
    assert supports_effort(model, "high", CATALOG)
    assert not supports_effort(model, "xhigh", CATALOG)
    assert not supports_effort(model, "max", CATALOG)
    assert fit_effort(model, "max", CATALOG) == "high"


def _request(model: str, provider_config: dict | None = None) -> ChatRequest:
    return ChatRequest(
        model=model,
        system_prompt="s",
        user_content="u",
        working_dir="/w",
        session_id="sid",
        backend="opencode",
        provider_config=provider_config,
    )


def test_to_body_attaches_provider_config_only_for_ext_and_refuses_missing() -> None:
    config = {
        "slug": "gw",
        "protocol": "anthropic",
        "base_url": "https://gw.example.com",
        "api_key": "sk-secret",
        "model_id": "claude-sonnet-4-6",
        "extra_headers": {},
    }
    body = _request("opencode/ext/gw/claude-sonnet-4-6", config).to_body()
    assert body["provider_config"] == config
    assert "provider_config" not in _request("opencode/glm-5.4").to_body()
    with pytest.raises(ExternalProviderUnavailable):
        _request("opencode/ext/gw/claude-sonnet-4-6").to_body()


def test_external_only_node_is_selectable_with_bindings() -> None:
    provider = _provider()
    binding = _binding(provider)
    node = _node(
        {"opencode": {"installed": True, "login": "required", "custom_provider_v1": True}},
        is_active=True,
        draining=False,
        heartbeat_at=datetime.now(UTC),
    )
    relay = _relay(
        runtime_node_id=node.id,
        is_active=True,
        health_status="unknown",
    )
    assert backend_unavailable_reason(relay, node) == "login_required"
    assert backend_unavailable_reason(relay, node, [binding]) is None
    assert signed_in(relay, node) is False
    assert signed_in(relay, node, [binding]) is True
    assert usable_relay(relay, node) is False
    assert usable_relay(relay, node, [binding]) is True


@pytest.mark.parametrize(
    ("base_url", "protocol", "expected"),
    [
        ("https://gw.example.com", "openai_chat", "https://gw.example.com/v1/chat/completions"),
        ("https://gw.example.com/", "openai_responses", "https://gw.example.com/v1/responses"),
        (
            "https://gw.example.com/api/paas/v4",
            "openai_chat",
            "https://gw.example.com/api/paas/v4/chat/completions",
        ),
        (
            "https://gw.example.com/api/v3/",
            "openai_responses",
            "https://gw.example.com/api/v3/responses",
        ),
        (
            "https://gw.example.com/v1beta/openai",
            "openai_chat",
            "https://gw.example.com/v1beta/openai/chat/completions",
        ),
        (
            "https://gw.example.com/v1",
            "openai_chat",
            "https://gw.example.com/v1/chat/completions",
        ),
        ("https://gw.example.com", "anthropic", "https://gw.example.com/v1/messages"),
        ("https://gw.example.com/v1", "anthropic", "https://gw.example.com/v1/messages"),
        (
            "https://gw.example.com/anthropic",
            "anthropic",
            "https://gw.example.com/anthropic/v1/messages",
        ),
    ],
)
def test_test_target_url_handles_versioned_paths(
    base_url: str, protocol: str, expected: str
) -> None:
    assert probe_target_url(base_url, protocol) == expected


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("http://10.0.0.5:8080/v1", True),
        ("http://192.168.1.2/api/paas/v4", True),
        ("http://172.16.0.9/v1", True),
        ("http://[fd00::1]:8080/v1", True),
        ("http://169.254.169.254/latest/meta-data", False),
        ("http://[fe80::1]/v1", False),
        ("http://[::ffff:169.254.169.254]/v1", False),
        ("http://100.100.100.200/latest/meta-data", False),
        ("http://168.63.129.16/metadata", False),
        ("http://localhost:8080/v1", False),
        ("http://metadata.google.internal/computeMetadata/v1", False),
    ],
)
async def test_validate_probe_target_allows_private_and_blocks_metadata(
    url: str, allowed: bool
) -> None:
    if allowed:
        await validate_probe_target(url)
    else:
        with pytest.raises(CustomProviderError):
            await validate_probe_target(url)


async def test_validate_probe_target_checks_all_resolved_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def resolver(ips: list[str]):
        async def fake(host: str, port: int) -> list[str]:
            return ips

        return fake

    monkeypatch.setattr(custom_providers, "_probe_addresses", resolver(["10.1.2.3"]))
    await validate_probe_target("https://intranet.example.com/v1")

    monkeypatch.setattr(
        custom_providers,
        "_probe_addresses",
        resolver(["93.184.216.34", "169.254.169.254"]),
    )
    with pytest.raises(CustomProviderError):
        await validate_probe_target("https://evil.example.com/v1")


async def test_probe_provider_refuses_link_local_target_without_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cipher = Cipher(base64.b64decode(base64.b64encode(b"k" * 32)))
    provider = _provider(endpoints={"openai_chat": "http://169.254.169.254/latest/meta-data"})
    provider.api_key_enc = encrypt_api_key(cipher, "sk-secret")

    def no_client(timeout: float = 10.0) -> httpx.AsyncClient:
        raise AssertionError("blocked probe target must not create an HTTP client")

    monkeypatch.setattr(custom_providers, "_http_client", no_client)
    with pytest.raises(CustomProviderError):
        await probe_provider(cipher, provider, protocol="openai_chat")


def test_finalize_skips_runtime_health_and_quota_for_external_provider() -> None:
    from coreman.runtime.worker.chat.finalize import updates_runtime_account_state

    external = _request("opencode/ext/gw/claude-sonnet-4-6", {"slug": "gw"})
    subscription = _request("claude-sonnet-5-6")
    # External 401 / 429 failures and rate-limit frames belong to the external
    # gateway: they must not touch runtime health, auto-switch or subscription quota.
    assert updates_runtime_account_state(external, sandboxed=False) is False
    assert updates_runtime_account_state(external, sandboxed=True) is False
    assert updates_runtime_account_state(subscription, sandboxed=False) is True
    assert updates_runtime_account_state(subscription, sandboxed=True) is False
