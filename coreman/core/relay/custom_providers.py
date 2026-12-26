"""外部模型供应商：校验、密钥加解密、外部模型命名与请求配置解析。

平台把外部供应商的地址、密钥与模型列表存在 `model_providers`，按实例通过
`relay_provider_bindings` 放行。节点本地配置不落盘，每轮由平台在对话请求里带
`provider_config` 下发（密钥只在服务端解密，日志不得打印）。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, cast
from urllib.parse import urlparse, urlunparse

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    PROVIDER_PROTOCOLS,
    ModelProvider,
    RelayProviderBinding,
    RelayServer,
    RuntimeNode,
)
from coreman.core.db.models.bots import Bot
from coreman.core.relay.safe_transport import allowed_address, validate_host
from coreman.core.timeutils import utcnow

# 协议枚举与模型里的 CheckConstraint 共用同一份定义。
PROTOCOLS: tuple[str, ...] = PROVIDER_PROTOCOLS
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,49}$")
EXT_NAMESPACE = "ext"
API_KEY_AAD = "model_providers.api_key_enc"
EXTRA_HEADERS_AAD = "model_providers.extra_headers_enc"
HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

# 各 Agent 实例允许的协议；元组顺序也是未指定协议时的默认选择顺序。
BACKEND_PROTOCOLS: dict[str, tuple[str, ...]] = {
    "opencode": ("openai_chat", "openai_responses", "anthropic"),
}
UNSUPPORTED_BACKENDS = {
    "claude": "Claude Code 暂不支持自定义外部模型",
    "codex": "Codex 暂不支持自定义外部模型",
    "antigravity": "Antigravity 不支持自定义外部模型",
}
MAX_MODELS = 500
MAX_ALLOWED_MODELS = 200
MAX_HEADERS = 50
HEARTBEAT_HEALTH_DETAIL = "AI 未安装或未登录"


class CustomProviderError(ValueError):
    """供应商/绑定/外部模型校验失败（API 层按 422 返回）。"""


class ExternalProviderUnavailable(CustomProviderError):
    """外部模型在当前运行时不可用（未绑定、已停用、旧节点）。"""


# ---- 校验 ---------------------------------------------------------------------


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
        raise CustomProviderError(
            "slug 只能包含小写字母、数字、下划线和连字符，且以字母或数字开头，最长 50 位"
        )
    return slug


def validate_endpoints(endpoints: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(endpoints, Mapping) or not endpoints:
        raise CustomProviderError(
            "至少配置一个协议地址（anthropic / openai_responses / openai_chat）"
        )
    if len(endpoints) > len(PROTOCOLS):
        raise CustomProviderError("endpoints 只能包含 anthropic、openai_responses、openai_chat")
    out: dict[str, str] = {}
    for protocol, url in endpoints.items():
        if protocol not in PROTOCOLS:
            raise CustomProviderError(f"未知协议：{protocol}")
        if not isinstance(url, str):
            raise CustomProviderError(f"{protocol} 的地址必须是字符串")
        cleaned = url.strip()
        if not cleaned or len(cleaned) > 500:
            raise CustomProviderError(f"{protocol} 的地址长度不合法")
        if any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
            raise CustomProviderError(f"{protocol} 的地址不能包含空白或控制字符")
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise CustomProviderError(f"{protocol} 的地址只支持 http:// 或 https://")
        out[protocol] = cleaned
    return out


def validate_extra_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    if headers is None:
        return {}
    if not isinstance(headers, Mapping):
        raise CustomProviderError("extra_headers 必须是字符串映射")
    if len(headers) > MAX_HEADERS:
        raise CustomProviderError("自定义请求头过多")
    out: dict[str, str] = {}
    for key, value in headers.items():
        if not isinstance(key, str) or not HEADER_NAME_RE.fullmatch(key):
            raise CustomProviderError("自定义请求头名称不合法")
        if not isinstance(value, str) or len(value.encode()) > 4096:
            raise CustomProviderError(f"自定义请求头 {key} 的值不合法")
        if "\r" in value or "\n" in value or "\x00" in value:
            raise CustomProviderError(f"自定义请求头 {key} 的值不能包含换行或控制字符")
        out[key] = value
    if len(json.dumps(out, ensure_ascii=False).encode()) > 32 * 1024:
        raise CustomProviderError("自定义请求头总大小不能超过 32 KB")
    return out


def normalize_models(models: Sequence[Any] | None) -> list[dict[str, Any]]:
    if models is None:
        return []
    if isinstance(models, (str, bytes)) or not isinstance(models, Sequence):
        raise CustomProviderError("models 必须是列表")
    if len(models) > MAX_MODELS:
        raise CustomProviderError("模型数量过多")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in models:
        data = item.model_dump() if hasattr(item, "model_dump") else item
        if not isinstance(data, Mapping):
            raise CustomProviderError("模型条目必须是对象")
        raw_id = data.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip() or len(raw_id.strip()) > 200:
            raise CustomProviderError("模型 id 不能为空且不超过 200 字符")
        model_id = raw_id.strip()
        if any(ord(ch) < 32 for ch in model_id) or any(ch.isspace() for ch in model_id):
            raise CustomProviderError(f"模型 id 不能包含空白或控制字符：{model_id!r}")
        if model_id in seen:
            raise CustomProviderError(f"模型 id 重复：{model_id}")
        seen.add(model_id)
        display = data.get("display_name")
        if display is not None:
            if not isinstance(display, str) or len(display) > 200:
                raise CustomProviderError(f"模型 {model_id} 的显示名称不合法")
        out.append(
            {
                "id": model_id,
                "display_name": display,
                "supports_xhigh": bool(data.get("supports_xhigh", False)),
                "supports_max": bool(data.get("supports_max", False)),
            }
        )
    return out


def validate_allowed_models(
    allowed: Sequence[str], provider: ModelProvider | dict[str, Any]
) -> list[str]:
    if isinstance(allowed, (str, bytes)) or not isinstance(allowed, Sequence):
        raise CustomProviderError("allowed_models 必须是模型 id 列表")
    models = provider.models if isinstance(provider, ModelProvider) else provider.get("models", [])
    known = {
        str(item.get("id"))
        for item in (models or [])
        if isinstance(item, Mapping) and item.get("id")
    }
    out: list[str] = []
    for value in allowed:
        if not isinstance(value, str) or not value.strip():
            raise CustomProviderError("allowed_models 里不能有空的模型 id")
        model_id = value.strip()
        if model_id not in known:
            raise CustomProviderError(f"模型 {model_id} 不在该供应商登记的模型列表中")
        if model_id not in out:
            out.append(model_id)
    if not out:
        raise CustomProviderError("至少放行一个外部模型")
    if len(out) > MAX_ALLOWED_MODELS:
        raise CustomProviderError("放行的模型数量过多")
    return out


def validate_protocol_for_backend(backend: str, protocol: str, endpoints: Mapping[str, Any]) -> str:
    if backend in UNSUPPORTED_BACKENDS:
        raise CustomProviderError(UNSUPPORTED_BACKENDS[backend])
    allowed = BACKEND_PROTOCOLS.get(backend)
    if allowed is None:
        raise CustomProviderError(f"未知的 AI 后端：{backend}")
    if protocol not in PROTOCOLS:
        raise CustomProviderError(f"未知协议：{protocol}")
    if protocol not in allowed:
        raise CustomProviderError(f"{backend} 不支持 {protocol} 协议")
    if protocol not in (endpoints or {}):
        raise CustomProviderError(f"供应商未配置 {protocol} 协议的地址")
    return protocol


def choose_protocol(
    backend: str, endpoints: Mapping[str, Any], requested: str | None = None
) -> str:
    if backend in UNSUPPORTED_BACKENDS:
        raise CustomProviderError(UNSUPPORTED_BACKENDS[backend])
    allowed = BACKEND_PROTOCOLS.get(backend)
    if allowed is None:
        raise CustomProviderError(f"未知的 AI 后端：{backend}")
    if requested is not None:
        return validate_protocol_for_backend(backend, requested, endpoints)
    for protocol in allowed:
        if protocol in (endpoints or {}):
            return protocol
    raise CustomProviderError(f"供应商未配置 {backend} 支持的协议地址")


# ---- 加解密 -------------------------------------------------------------------


def encrypt_api_key(cipher: Cipher, api_key: str) -> str:
    if not api_key:
        raise CustomProviderError("api_key 不能为空")
    return cipher.encrypt(api_key, API_KEY_AAD)


def decrypt_api_key(cipher: Cipher, token: str) -> str:
    return cipher.decrypt(token, API_KEY_AAD)


def encrypt_extra_headers(cipher: Cipher, headers: Mapping[str, Any] | None) -> str | None:
    cleaned = validate_extra_headers(headers)
    if not cleaned:
        return None
    return cipher.encrypt(
        json.dumps(cleaned, ensure_ascii=False, sort_keys=True), EXTRA_HEADERS_AAD
    )


def decrypt_extra_headers(cipher: Cipher, token: str | None) -> dict[str, str]:
    if not token:
        return {}
    raw = json.loads(cipher.decrypt(token, EXTRA_HEADERS_AAD))
    return {str(k): str(v) for k, v in raw.items()}


# ---- 外部模型命名 -------------------------------------------------------------


def make_ext_model(backend: str, slug: str, model_id: str) -> str:
    return f"{backend}/{EXT_NAMESPACE}/{slug}/{model_id}"


def is_ext_model(model: str) -> bool:
    """是否形如 `<backend>/ext/...`（包括格式不完整的外部模型名，便于直接拒绝）。"""
    parts = model.split("/", 2)
    return len(parts) == 3 and parts[1] == EXT_NAMESPACE


def parse_ext_model(model: str) -> tuple[str, str, str] | None:
    """解析 `<backend>/ext/<provider_slug>/<model_id>`；不合法返回 None。"""
    parts = model.split("/", 3)
    if len(parts) != 4 or parts[1] != EXT_NAMESPACE:
        return None
    backend, _, slug, model_id = parts
    if backend not in BACKEND_PROTOCOLS or not slug or not model_id:
        return None
    return backend, slug, model_id


def provider_model_entry(provider: ModelProvider, model_id: str) -> dict[str, Any] | None:
    for item in provider.models or []:
        if isinstance(item, Mapping) and item.get("id") == model_id:
            return dict(item)
    return None


def _binding_provider(binding: RelayProviderBinding) -> ModelProvider | None:
    # 使用显式加载的 relationship，避免异步会话里触发隐式 lazy load。
    provider = binding.__dict__.get("provider")
    return provider if isinstance(provider, ModelProvider) else None


def binding_models(relay: RelayServer, binding: RelayProviderBinding) -> list[str]:
    """该绑定对当前实例实际放行的外部模型名；绑定/供应商无效时为空。"""
    provider = _binding_provider(binding)
    if provider is None or binding.is_active is False or provider.is_active is False:
        return []
    backend = relay.model_provider
    if backend not in BACKEND_PROTOCOLS:
        return []
    try:
        validate_protocol_for_backend(backend, binding.protocol, provider.endpoints or {})
    except CustomProviderError:
        return []
    known = {
        str(item.get("id"))
        for item in (provider.models or [])
        if isinstance(item, Mapping) and item.get("id")
    }
    return [
        make_ext_model(backend, provider.slug, model_id)
        for model_id in binding.allowed_models or []
        if model_id in known
    ]


def binding_summary(relay: RelayServer, binding: RelayProviderBinding) -> dict[str, Any]:
    """绑定摘要（列表与实例视图共用；不含任何密钥）。"""
    provider = _binding_provider(binding)
    return {
        "id": str(binding.id),
        "provider_id": str(binding.provider_id),
        "provider_slug": provider.slug if provider is not None else None,
        "provider_display_name": provider.display_name if provider is not None else None,
        "provider_active": provider.is_active is not False if provider is not None else False,
        "protocol": binding.protocol,
        "allowed_models": list(binding.allowed_models or []),
        "effective_models": binding_models(relay, binding),
        "is_active": binding.is_active,
    }


def ext_models_for_relay(
    relay: RelayServer,
    bindings: Sequence[RelayProviderBinding] | None = None,
    *,
    node: RuntimeNode | None = None,
) -> list[str]:
    backend = relay.model_provider
    if backend not in BACKEND_PROTOCOLS:
        return []
    if node is not None and not node_supports_custom_providers(node, backend):
        return []
    out: list[str] = []
    for binding in bindings or ():
        out.extend(binding_models(relay, binding))
    return list(dict.fromkeys(out))


def capabilities_support_custom_providers(
    capabilities: Mapping[str, Any] | None, backend: str
) -> bool:
    cap = (capabilities or {}).get(backend)
    return isinstance(cap, Mapping) and cap.get("custom_provider_v1") is True


def node_supports_custom_providers(node: RuntimeNode | None, backend: str) -> bool:
    return node is not None and capabilities_support_custom_providers(
        node.capabilities or {}, backend
    )


def has_valid_external_binding(
    relay: RelayServer,
    bindings: Sequence[RelayProviderBinding] | None = None,
    *,
    node: RuntimeNode | None = None,
    capabilities: Mapping[str, Any] | None = None,
) -> bool:
    backend = relay.model_provider
    if backend not in BACKEND_PROTOCOLS:
        return False
    if node is not None and not node_supports_custom_providers(node, backend):
        return False
    if capabilities is not None and not capabilities_support_custom_providers(
        capabilities, backend
    ):
        return False
    return any(binding_models(relay, binding) for binding in bindings or ())


# ---- 读取绑定 -----------------------------------------------------------------


async def load_bindings(
    session: AsyncSession,
    relay_ids: set[uuid.UUID] | None = None,
    *,
    active_only: bool = False,
) -> dict[uuid.UUID, list[RelayProviderBinding]]:
    """按实例批量读取绑定（带 provider）；没有绑定的实例不在结果里。"""
    stmt = (
        select(RelayProviderBinding)
        .options(selectinload(RelayProviderBinding.provider))
        .order_by(RelayProviderBinding.created_at, RelayProviderBinding.id)
        .execution_options(populate_existing=True)
    )
    if relay_ids is not None:
        if not relay_ids:
            return {}
        stmt = stmt.where(RelayProviderBinding.relay_server_id.in_(relay_ids))
    if active_only:
        stmt = stmt.where(RelayProviderBinding.is_active.is_(True))
    rows = (await session.scalars(stmt)).all()
    out: dict[uuid.UUID, list[RelayProviderBinding]] = {}
    for row in rows:
        out.setdefault(row.relay_server_id, []).append(row)
    return out


async def load_bindings_for_relay(
    session: AsyncSession, relay_id: uuid.UUID, *, active_only: bool = False
) -> list[RelayProviderBinding]:
    return (await load_bindings(session, {relay_id}, active_only=active_only)).get(relay_id, [])


async def sync_external_only_health(
    session: AsyncSession,
    relays: Sequence[RelayServer],
    *,
    now: datetime | None = None,
) -> None:
    """按节点当前能力与有效绑定，即时同步纯外部（login=required）实例的 health_status。

    与心跳同一口径：有有效外部绑定时不标 auth_fail（恢复 unknown）；失去有效绑定时恢复
    auth_fail。绑定/供应商启停后立即调用，无需等下一次心跳。
    """
    if not relays:
        return
    node_ids = {relay.runtime_node_id for relay in relays if relay.runtime_node_id is not None}
    if not node_ids:
        return
    nodes = {
        node.id: node
        for node in (
            await session.scalars(select(RuntimeNode).where(RuntimeNode.id.in_(node_ids)))
        ).all()
    }
    bindings_by_relay = await load_bindings(session, {relay.id for relay in relays})
    moment = now or utcnow()
    for relay in relays:
        node = nodes.get(relay.runtime_node_id) if relay.runtime_node_id else None
        if node is None:
            continue
        cap = (node.capabilities or {}).get(relay.model_provider)
        if not isinstance(cap, Mapping):
            continue
        if cap.get("installed") is not True or cap.get("login") != "required":
            continue
        available = cap.get("custom_provider_v1") is True and has_valid_external_binding(
            relay, bindings_by_relay.get(relay.id, [])
        )
        if available:
            if relay.health_status in ("down", "auth_fail"):
                relay.health_status = "unknown"
                relay.health_detail = None
                relay.health_checked_at = moment
        else:
            relay.health_status = "auth_fail"
            relay.health_detail = str(cap.get("detail") or HEARTBEAT_HEALTH_DETAIL)
            relay.health_checked_at = moment


async def load_binding_by_id(
    session: AsyncSession, binding_id: uuid.UUID
) -> RelayProviderBinding | None:
    return cast(
        RelayProviderBinding | None,
        await session.scalar(
            select(RelayProviderBinding)
            .options(selectinload(RelayProviderBinding.provider))
            .where(RelayProviderBinding.id == binding_id)
            .execution_options(populate_existing=True)
        ),
    )


async def load_provider_by_slug(session: AsyncSession, slug: str) -> ModelProvider | None:
    return cast(
        ModelProvider | None,
        await session.scalar(select(ModelProvider).where(ModelProvider.slug == slug)),
    )


# ---- 绑定约束与解析 -----------------------------------------------------------


async def assistant_only_reason(
    session: AsyncSession, relay: RelayServer, node: RuntimeNode | None
) -> str | None:
    """个人助理池/专用节点不能绑定外部供应商（沙箱网络白名单尚不支持自定义域名）。"""
    if relay.assistant_pool:
        return "个人助理池实例不能绑定外部模型供应商"
    if node is not None:
        caps = node.capabilities or {}
        if any(
            isinstance(cap, Mapping) and cap.get("assistant_sandbox_v1") is True
            for cap in caps.values()
        ):
            return "个人助理专用节点不能绑定外部模型供应商"
        pooled = await session.scalar(
            select(RelayServer.id)
            .where(
                RelayServer.runtime_node_id == node.id,
                RelayServer.assistant_pool.is_(True),
            )
            .limit(1)
        )
        if pooled is not None:
            return "个人助理池节点不能绑定外部模型供应商"
        assistant = await session.scalar(
            select(Bot.id)
            .where(
                Bot.kind == "assistant",
                or_(
                    Bot.relay_server_id == relay.id,
                    Bot.workspace_target_relay_id == relay.id,
                ),
            )
            .limit(1)
        )
        if assistant is not None:
            return "承载个人助理的实例不能绑定外部模型供应商"
    return None


def validate_binding_target(
    relay: RelayServer,
    node: RuntimeNode | None,
    protocol: str | None,
    provider: ModelProvider,
    allowed_models: Sequence[str],
) -> tuple[str, list[str]]:
    """校验实例与供应商/协议/模型的兼容性，返回 `(protocol, normalized_allowed_models)`。"""
    backend = relay.model_provider
    if backend in UNSUPPORTED_BACKENDS:
        raise CustomProviderError(UNSUPPORTED_BACKENDS[backend])
    if backend not in BACKEND_PROTOCOLS:
        raise CustomProviderError(f"未知的 AI 后端：{backend}")
    if relay.runtime_node_id is None or node is None:
        raise CustomProviderError("目标运行时未绑定节点，不能绑定外部供应商")
    if not node_supports_custom_providers(node, backend):
        raise CustomProviderError("目标 Runtime 版本不支持自定义模型供应商，请升级 Runtime")
    chosen = choose_protocol(backend, provider.endpoints or {}, protocol)
    models = validate_allowed_models(allowed_models, provider)
    return chosen, models


async def _resolve_binding(
    session: AsyncSession,
    relay: RelayServer,
    model: str,
    *,
    node: RuntimeNode | None = None,
    bindings: Sequence[RelayProviderBinding] | None = None,
) -> tuple[RelayProviderBinding, ModelProvider, str]:
    parsed = parse_ext_model(model)
    if parsed is None:
        raise ExternalProviderUnavailable("外部模型名称不合法")
    backend, slug, model_id = parsed
    if backend != relay.model_provider:
        raise ExternalProviderUnavailable("外部模型与目标运行时不属于同一种 AI 后端")
    if backend in UNSUPPORTED_BACKENDS:
        raise ExternalProviderUnavailable(UNSUPPORTED_BACKENDS[backend])
    if node is None and relay.runtime_node_id is not None:
        node = await session.get(RuntimeNode, relay.runtime_node_id)
    if node is None or relay.runtime_node_id is None:
        raise ExternalProviderUnavailable("运行时实例未绑定节点")
    if not node_supports_custom_providers(node, backend):
        raise ExternalProviderUnavailable("目标 Runtime 版本不支持自定义模型供应商，请升级 Runtime")
    if bindings is None:
        bindings = await load_bindings_for_relay(session, relay.id)
    binding = next(
        (
            item
            for item in bindings
            if (provider := _binding_provider(item)) is not None and provider.slug == slug
        ),
        None,
    )
    if binding is None:
        raise ExternalProviderUnavailable("当前运行时未绑定该外部模型供应商")
    provider = _binding_provider(binding)
    assert provider is not None
    if not binding.is_active or not provider.is_active:
        raise ExternalProviderUnavailable("外部模型供应商或绑定已停用")
    validate_protocol_for_backend(backend, binding.protocol, provider.endpoints or {})
    if provider_model_entry(provider, model_id) is None:
        raise ExternalProviderUnavailable("模型不在该供应商登记的模型列表中")
    if model_id not in (binding.allowed_models or []):
        raise ExternalProviderUnavailable("该模型未在当前运行时放行")
    return binding, provider, model_id


async def validate_external_model(
    session: AsyncSession,
    relay: RelayServer,
    model: str,
    *,
    node: RuntimeNode | None = None,
    bindings: Sequence[RelayProviderBinding] | None = None,
) -> None:
    """校验 `<backend>/ext/...` 模型在当前实例可用；非外部模型直接返回。"""
    if not is_ext_model(model):
        return
    await _resolve_binding(session, relay, model, node=node, bindings=bindings)


def build_provider_config(
    cipher: Cipher,
    relay: RelayServer,
    binding: RelayProviderBinding,
    provider: ModelProvider,
    model_id: str,
) -> dict[str, Any]:
    protocol = binding.protocol
    base_url = (provider.endpoints or {}).get(protocol)
    if not base_url:
        raise ExternalProviderUnavailable(f"供应商未配置 {protocol} 协议的地址")
    try:
        api_key = decrypt_api_key(cipher, provider.api_key_enc)
        extra_headers = decrypt_extra_headers(cipher, provider.extra_headers_enc)
    except Exception as exc:  # noqa: BLE001 密文损坏/主密钥不对都按不可用处理
        raise ExternalProviderUnavailable("外部模型供应商密钥解密失败") from exc
    return {
        "slug": provider.slug,
        "protocol": protocol,
        "base_url": base_url,
        "api_key": api_key,
        "model_id": model_id,
        "allowed_models": list(binding.allowed_models or []),
        "extra_headers": extra_headers,
    }


async def resolve_provider_config(
    session: AsyncSession,
    relay: RelayServer,
    model: str,
    cipher: Cipher,
    *,
    node: RuntimeNode | None = None,
    bindings: Sequence[RelayProviderBinding] | None = None,
) -> dict[str, Any] | None:
    """对话派发前解析 `provider_config`；非外部模型返回 None，不可用时抛异常拒绝。"""
    if not is_ext_model(model):
        return None
    binding, provider, model_id = await _resolve_binding(
        session, relay, model, node=node, bindings=bindings
    )
    return build_provider_config(cipher, relay, binding, provider, model_id)


# ---- 连通性测试 ---------------------------------------------------------------


def _join_test_url(base_url: str, suffix: str) -> str:
    parsed = urlparse(base_url)
    base = parsed.path.rstrip("/")
    if base.endswith("/v1") and suffix.startswith("/v1/"):
        suffix = suffix[len("/v1") :]
    return urlunparse(parsed._replace(path=base + suffix))


def test_target_url(base_url: str, protocol: str) -> str:
    if protocol == "anthropic":
        return _join_test_url(base_url, "/v1/messages")
    suffix = "/chat/completions" if protocol == "openai_chat" else "/responses"
    # openai_chat / openai_responses 可能部署在带版本前缀的网关上（如 /api/paas/v4、
    # /v1beta/openai）：始终直接拼在既有 path 后面；只有 base_url 没有 path 时才补 /v1。
    if urlparse(base_url).path.strip("/"):
        return _join_test_url(base_url, suffix)
    return _join_test_url(base_url, "/v1" + suffix)


async def _probe_addresses(host: str, port: int) -> list[str] | None:
    """解析目标主机；解析失败返回 None（交给实际请求按网络错误回报）。"""
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM),
            timeout=5,
        )
    except (OSError, TimeoutError):
        return None
    return [str(info[4][0]) for info in infos]


def _probe_ip_allowed(address: str) -> bool:
    try:
        return allowed_address(address)
    except ValueError:
        return False


async def validate_probe_target(url: str) -> None:
    """连通性测试目标校验：允许 RFC1918 私网，拒绝链路本地 / 回环 / 云元数据地址。"""
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        raise CustomProviderError("供应商地址缺少主机名")
    try:
        validate_host(host)
    except ValueError as exc:
        raise CustomProviderError("供应商地址指向不允许访问的主机") from exc
    try:
        ipaddress.ip_address(host)
        return
    except ValueError:
        pass
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise CustomProviderError("供应商地址端口不合法") from exc
    addresses = await _probe_addresses(host, port)
    if addresses is not None and (
        not addresses or any(not _probe_ip_allowed(address) for address in addresses)
    ):
        raise CustomProviderError("供应商地址解析到了不允许访问的网段")


def _http_client(timeout: float = 10.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False)


def _redact(text: str, secrets: Sequence[str]) -> str:
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return out.replace("\r", " ").replace("\n", " ")[:200]


async def probe_provider(
    cipher: Cipher,
    provider: ModelProvider,
    *,
    protocol: str | None = None,
    model_id: str | None = None,
) -> dict[str, Any]:
    """用最小请求测试供应商连通性；返回结果对象，网络错误按 ok=False 返回。"""
    endpoints = validate_endpoints(provider.endpoints or {})
    if protocol is None:
        protocol = next((p for p in PROTOCOLS if p in endpoints), None)
        if protocol is None:
            raise CustomProviderError("供应商未配置任何协议地址")
    elif protocol not in PROTOCOLS:
        raise CustomProviderError(f"未知协议：{protocol}")
    if protocol not in endpoints:
        raise CustomProviderError(f"供应商未配置 {protocol} 协议的地址")
    models = provider.models or []
    known_ids = [str(m.get("id")) for m in models if isinstance(m, Mapping) and m.get("id")]
    if model_id is None:
        if not known_ids:
            raise CustomProviderError("供应商还没有登记模型，无法测试连通性")
        model_id = known_ids[0]
    elif model_id not in known_ids:
        raise CustomProviderError(f"模型 {model_id} 不在该供应商登记的模型列表中")
    try:
        api_key = decrypt_api_key(cipher, provider.api_key_enc)
        extra_headers = decrypt_extra_headers(cipher, provider.extra_headers_enc)
    except Exception as exc:  # noqa: BLE001
        raise CustomProviderError("供应商密钥解密失败") from exc
    url = test_target_url(endpoints[protocol], protocol)
    await validate_probe_target(url)
    headers = {"content-type": "application/json"}
    if protocol == "anthropic":
        headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
        body: dict[str, Any] = {
            "model": model_id,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }
    elif protocol == "openai_chat":
        headers["Authorization"] = f"Bearer {api_key}"
        body = {
            "model": model_id,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "ping"}],
        }
    else:
        headers["Authorization"] = f"Bearer {api_key}"
        body = {"model": model_id, "input": "ping", "max_output_tokens": 1}
    headers.update(extra_headers)
    started = time.monotonic()
    status_code: int | None = None
    ok = False
    message = ""
    secrets = [api_key, *extra_headers.values()]
    try:
        async with _http_client() as client:
            response = await client.post(url, headers=headers, json=body)
            status_code = response.status_code
            ok = 200 <= status_code < 300
            if ok:
                message = "连通性测试成功"
            else:
                detail = _redact(response.text, secrets)
                message = f"HTTP {status_code}" + (f": {detail}" if detail else "")
    except httpx.TimeoutException:
        message = "连接超时"
    except httpx.HTTPError as exc:
        message = f"连接失败：{type(exc).__name__}"
    except Exception as exc:  # noqa: BLE001 网络/URL 问题都给管理员看结果
        message = f"连接失败：{type(exc).__name__}"
    return {
        "ok": ok,
        "protocol": protocol,
        "model_id": model_id,
        "status_code": status_code,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "message": message,
    }
