"""外部模型供应商核心逻辑单测：校验、加解密、模型命名与有效模型集。"""

from __future__ import annotations

import base64
import uuid

import pytest

from coreman.core.crypto import Cipher, DecryptError
from coreman.core.db.models import (
    ModelCatalog,
    ModelProvider,
    RelayProviderBinding,
    RelayServer,
    RuntimeNode,
)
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
    validate_allowed_models,
    validate_endpoints,
    validate_extra_headers,
    validate_protocol_for_backend,
    validate_slug,
)
from coreman.core.relay.models import (
    effective_models,
    fit_effort,
    relay_default_model,
    supports_effort,
)

CATALOG = [
    ModelCatalog(
        provider="claude",
        model="claude-sonnet-5-6",
        is_default=True,
        retired=False,
        supports_xhigh=True,
        supports_max=True,
        sort_order=100,
    ),
    ModelCatalog(
        provider="claude",
        model="claude-haiku-5-5",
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
                "supports_xhigh": False,
                "supports_max": True,
            },
            {
                "id": "gpt-5.4",
                "display_name": None,
                "supports_xhigh": True,
                "supports_max": False,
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
        "protocol": "anthropic",
        "allowed_models": ["claude-sonnet-4-6"],
        "is_active": True,
        "provider": provider,
    }
    values.update(overrides)
    return RelayProviderBinding(**values)


def _relay(**overrides: object) -> RelayServer:
    values: dict[str, object] = {
        "name": "r",
        "model_provider": "claude",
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
    assert choose_protocol("claude", endpoints) == "anthropic"
    assert choose_protocol("codex", endpoints) == "openai_responses"
    assert choose_protocol("opencode", endpoints) == "openai_chat"
    assert choose_protocol("codex", endpoints, "openai_chat") == "openai_chat"
    assert choose_protocol("opencode", endpoints, "anthropic") == "anthropic"
    for backend, protocol in (
        ("claude", "openai_chat"),
        ("codex", "anthropic"),
        ("opencode", "bogus"),
        ("antigravity", "anthropic"),
    ):
        with pytest.raises(CustomProviderError):
            validate_protocol_for_backend(backend, protocol, endpoints)
    with pytest.raises(CustomProviderError):
        choose_protocol("codex", {"anthropic": "https://gw.example.com"})


def test_model_normalization_and_allowed_subset() -> None:
    models = normalize_models(
        [
            {
                "id": " m1 ",
                "display_name": "Model 1",
                "supports_xhigh": True,
                "supports_max": 0,
            }
        ]
    )
    assert models == [
        {
            "id": "m1",
            "display_name": "Model 1",
            "supports_xhigh": True,
            "supports_max": False,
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
    name = make_ext_model("claude", "my-gw", "claude-sonnet-4-6")
    assert name == "claude/ext/my-gw/claude-sonnet-4-6"
    assert is_ext_model(name)
    assert parse_ext_model(name) == ("claude", "my-gw", "claude-sonnet-4-6")
    nested = make_ext_model("opencode", "ds", "deepseek/deepseek-v3")
    assert parse_ext_model(nested) == ("opencode", "ds", "deepseek/deepseek-v3")
    assert not is_ext_model("claude-opus-5-6")
    assert is_ext_model("claude/ext/only-slug")
    assert parse_ext_model("claude/ext/only-slug") is None


def test_effective_models_merges_external_and_respects_subscription_switch() -> None:
    provider = _provider()
    binding = _binding(provider)
    relay = _relay()
    ext = "claude/ext/gw/claude-sonnet-4-6"

    # 订阅与外部共存，外部不进入 inherit 自动继承集，只由显式绑定放行。
    assert effective_models(relay, CATALOG, [binding]) == [
        "claude-sonnet-5-6",
        "claude-haiku-5-5",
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
    node = _node({"claude": {"installed": True, "login": "required", "custom_provider_v1": True}})
    ext = "claude/ext/gw/claude-sonnet-4-6"
    assert effective_models(relay, CATALOG, [binding], node=node) == [ext]
    assert relay_default_model(relay, CATALOG, [binding], node=node) == ext

    # 旧节点没有 custom_provider_v1：既不能暴露外部模型，也不能暴露订阅模型。
    old_node = _node({"claude": {"installed": True, "login": "required"}})
    assert effective_models(relay, CATALOG, [binding], node=old_node) == []
    assert relay_default_model(relay, CATALOG, [binding], node=old_node) is None

    # 登录完成后订阅模型恢复，外部模型继续存在。
    ready = _node({"claude": {"installed": True, "login": "ready", "custom_provider_v1": True}})
    assert effective_models(relay, CATALOG, [binding], node=ready) == [
        "claude-sonnet-5-6",
        "claude-haiku-5-5",
        ext,
    ]


def test_external_model_effort_flags() -> None:
    provider = _provider()
    binding = _binding(provider)
    sonnet = "claude/ext/gw/claude-sonnet-4-6"
    gpt = "claude/ext/gw/gpt-5.4"
    assert supports_effort(sonnet, "max", CATALOG, [binding])
    assert not supports_effort(sonnet, "xhigh", CATALOG, [binding])
    assert supports_effort(gpt, "xhigh", CATALOG, [binding])
    assert not supports_effort(gpt, "max", CATALOG, [binding])
    assert fit_effort(sonnet, "xhigh", CATALOG, [binding]) == "high"
    assert fit_effort(gpt, "max", CATALOG, [binding]) == "xhigh"


def _request(model: str, provider_config: dict | None = None) -> ChatRequest:
    return ChatRequest(
        model=model,
        system_prompt="s",
        user_content="u",
        working_dir="/w",
        session_id="sid",
        backend="claude",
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
    body = _request("claude/ext/gw/claude-sonnet-4-6", config).to_body()
    assert body["provider_config"] == config
    assert "provider_config" not in _request("claude-sonnet-5-6").to_body()
    with pytest.raises(ExternalProviderUnavailable):
        _request("claude/ext/gw/claude-sonnet-4-6").to_body()
