"""模型目录的读取、有效模型集与默认模型。

`load_catalog` 原先住在 `coreman/api/routers/model_catalog.py`，限流自动切换
把它拉了进来：worker 不该为了读一张目录表去 import FastAPI 路由模块。原位置再导出。
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    EFFORT_LEVELS,
    ModelCatalog,
    RelayProviderBinding,
    RelayServer,
    RuntimeNode,
)
from coreman.core.relay.custom_providers import (
    ext_models_for_relay,
    is_ext_model,
    parse_ext_model,
)
from coreman.core.runtime_nodes.common import BACKENDS as BACKENDS
from coreman.core.runtime_nodes.common import Backend as Backend

# 官方文档里各模型在 high 之上还支持哪些思考档位（2026-09-19 核对；GPT-6 Sol
# 于 2026-09-27 补，GPT-6.1 Sol 于 2026-10-04 补，Haiku 5.5 于 2026-10-09 补，
# GPT-6.2 Sol / Astra 于 2026-11-18 补：官方页面未列档位，按上一代预填；GPT-6.3 Astra 于
# 2026-12-12 补，Opus 5.6、Sonnet 5.6 于 2026-12-22 补）。
# Claude：platform.claude.com/docs/en/build-with-claude/effort。Claude Code 的 --effort 用同一套
#   档位，模型不支持时降到不超过它的最高档（Opus 4.6 的 xhigh 按 high 跑）；Opus 4.5 只有
#   low/medium/high，Haiku 4.5、Sonnet 4.5 不支持 effort 参数。
# Codex：developers.openai.com/api/docs/models/<模型名>，Codex CLI 0.154 起认 max。
# 目录新增模型时据此预填 supports_xhigh / supports_max；没收录的模型默认都不支持，由管理员在
# 目录里勾选。迁移 0043 按这张表修正了已有目录行，这里改动不会回写已有行。
_XHIGH_MAX = frozenset({"xhigh", "max"})
_XHIGH = frozenset({"xhigh"})
_MAX = frozenset({"max"})
_NONE: frozenset[str] = frozenset()
EXTRA_EFFORTS: dict[str, frozenset[str]] = {
    "claude-fable-5-1": _XHIGH_MAX,
    "claude-fable-5": _XHIGH_MAX,
    "claude-mythos-5-1": _XHIGH_MAX,
    "claude-mythos-5": _XHIGH_MAX,
    "claude-mythos-preview": _MAX,
    "claude-opus-5-6": _XHIGH_MAX,
    "claude-opus-5": _XHIGH_MAX,
    "claude-opus-4-8": _XHIGH_MAX,
    "claude-opus-4-7": _XHIGH_MAX,
    "claude-opus-4-6": _MAX,
    "claude-opus-4-5": _NONE,
    "claude-sonnet-5-6": _XHIGH_MAX,
    "claude-sonnet-5": _XHIGH_MAX,
    "claude-sonnet-4-6": _MAX,
    "claude-sonnet-4-5": _NONE,
    "claude-haiku-5-5": _XHIGH_MAX,
    "claude-haiku-4-5": _NONE,
    "gpt-6.3-astra": _XHIGH_MAX,
    "gpt-6.2-sol": _XHIGH_MAX,
    "gpt-6.2-astra": _XHIGH_MAX,
    "gpt-6.1-sol": _XHIGH_MAX,
    "gpt-6-sol": _XHIGH_MAX,
    "gpt-6-astra": _XHIGH_MAX,
    "gpt-5.6-sol": _XHIGH_MAX,
    "gpt-5.6-terra": _XHIGH_MAX,
    "gpt-5.6-luna": _XHIGH_MAX,
    "gpt-5.5": _XHIGH,
    "gpt-5.4": _XHIGH,
    "gpt-5.4-mini": _XHIGH,
    "gpt-5.3-codex": _XHIGH,
    "gpt-5.2": _XHIGH,
}
# Antigravity 自己定每个模型能选的思考档位（实测 agy 1.5.19 的 thought_level 选项）：同一个
# Claude 模型在它这里只到 high，所以不查上面那张表。它没有 max，驱动把 max 当 xhigh 传。
ANTIGRAVITY_EXTRA_EFFORTS: dict[str, frozenset[str]] = {
    "gemini-4-neon": _XHIGH,
    "gemini-4-hydrogen": _XHIGH,
}
# OpenCode Go 套餐的模型名前缀。
OPENCODE_GO = "opencode/opencode-go/"
# 快照日期后缀：claude-haiku-4-5-20251001、gpt-5.2-2025-12-11。
_SNAPSHOT_SUFFIX = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$")


def backend_of(model: str, provider: str | None = None) -> Backend:
    """按 provider 或模型名前缀判断后端：codex/、opencode/、antigravity/ 开头各走自己的后端，
    其余走 claude。"""
    if provider in ("codex", "opencode", "antigravity", "claude"):
        return provider  # type: ignore[return-value]
    if model.startswith("codex/"):
        return "codex"
    if model.startswith("opencode/"):
        return "opencode"
    if model.startswith("antigravity/"):
        return "antigravity"
    return "claude"


def catalog_sorted(rows: Sequence[ModelCatalog]) -> list[ModelCatalog]:
    """目录展示顺序：sort_order 降序、model 升序。"""
    return sorted(rows, key=lambda r: (-r.sort_order, r.model))


def usable_catalog(
    provider: str, reported: Sequence[str] | None, catalog: Sequence[ModelCatalog]
) -> list[ModelCatalog]:
    """去掉节点登录的套餐用不了的目录行。

    OpenCode 能登录不同服务商的套餐，节点只上报已登录套餐的模型。上报了别的套餐、一个
    OpenCode Go 模型都没有，说明这台没登录 Go，去掉目录里的 Go 模型。其余情况不动：上报的
    列表不是账号白名单，管理员手工加的模型照样能用。
    """
    if provider != "opencode" or not reported:
        return list(catalog)
    if any(m.startswith(OPENCODE_GO) for m in reported):
        return list(catalog)
    return [r for r in catalog if not r.model.startswith(OPENCODE_GO)]


def subscription_models_allowed(relay: RelayServer, node: RuntimeNode | None = None) -> bool:
    """该实例是否暴露节点本地订阅模型：管理员没有关闭，且节点 CLI 不是未登录/未安装。"""
    if relay.allow_subscription_models is False:
        return False
    if node is None:
        return True
    cap = (node.capabilities or {}).get(relay.model_provider)
    if not isinstance(cap, dict):
        return True
    if cap.get("installed") is False:
        return False
    return cap.get("login") != "required"


def _subscription_models(relay: RelayServer, catalog: Sequence[ModelCatalog]) -> list[str]:
    """本地订阅可用模型：inherit 取 provider 未退役全部，restricted 取白名单交集。"""
    catalog = usable_catalog(relay.model_provider, relay.supported_models, catalog)
    mine = [r for r in catalog_sorted(catalog) if r.provider == relay.model_provider]
    if relay.supported_models_mode == "restricted":
        known = {r.model for r in mine}  # 含已退役
        return [m for m in (relay.supported_models or []) if m in known]
    return [r.model for r in mine if not r.retired]


def effective_models(
    relay: RelayServer,
    catalog: Sequence[ModelCatalog],
    bindings: Sequence[RelayProviderBinding] | None = None,
    *,
    node: RuntimeNode | None = None,
) -> list[str]:
    """relay 的有效模型集：订阅模型（视开关与节点登录态）加显式绑定的外部模型。

    外部模型不进入 inherit 自动继承集，必须通过 `relay_provider_bindings` 显式放行。
    """
    out: list[str] = []
    if subscription_models_allowed(relay, node):
        out.extend(_subscription_models(relay, catalog))
    out.extend(ext_models_for_relay(relay, bindings, node=node))
    return list(dict.fromkeys(out))


def default_model(provider: str, catalog: Sequence[ModelCatalog]) -> str | None:
    """provider 的默认模型：优先未退役且 is_default，否则排序后的第一个。"""
    mine = [r for r in catalog_sorted(catalog) if r.provider == provider and not r.retired]
    for r in mine:
        if r.is_default:
            return r.model
    return mine[0].model if mine else None


def reported_default_model(
    provider: str, reported: Sequence[str] | None, catalog: Sequence[ModelCatalog]
) -> str | None:
    """上报了这些模型的节点用的默认模型：目录默认它用不了时，取它上报的、目录里排最前的一个。"""
    usable = usable_catalog(provider, reported, catalog)
    if len(usable) == len(catalog):
        return default_model(provider, catalog)
    return default_model(provider, [r for r in usable if r.model in (reported or [])])


def relay_default_model(
    relay: RelayServer,
    catalog: Sequence[ModelCatalog],
    bindings: Sequence[RelayProviderBinding] | None = None,
    *,
    node: RuntimeNode | None = None,
    include_external: bool = True,
) -> str | None:
    """这个实例的默认模型：有订阅模型时沿用目录规则，否则退回绑定的第一个外部模型。

    `include_external=False` 给订阅模型的自动切换用：绝不把订阅模型自动改写成外部模型。
    """
    if subscription_models_allowed(relay, node):
        return reported_default_model(relay.model_provider, relay.supported_models, catalog)
    if not include_external:
        return None
    ext = ext_models_for_relay(relay, bindings, node=node)
    return ext[0] if ext else None


def _ext_model_flags(
    model: str, bindings: Sequence[RelayProviderBinding] | None
) -> dict[str, object] | None:
    parsed = parse_ext_model(model)
    if parsed is None or not bindings:
        return None
    _, slug, model_id = parsed
    for binding in bindings:
        provider = binding.__dict__.get("provider")
        if provider is None or getattr(provider, "slug", None) != slug:
            continue
        for entry in provider.models or []:
            if isinstance(entry, dict) and entry.get("id") == model_id:
                return entry
    return None


def supports_effort(
    model: str,
    effort: str,
    catalog: Sequence[ModelCatalog],
    bindings: Sequence[RelayProviderBinding] | None = None,
) -> bool:
    """该模型是否支持这个思考档位：xhigh / max 看目录标记，其余档位都支持。

    同一 model 可挂在多个 provider 下，任一行支持即可；外部模型看绑定的供应商模型登记。
    """
    if is_ext_model(model):
        if effort == "xhigh":
            entry = _ext_model_flags(model, bindings)
            return bool(entry and entry.get("supports_xhigh"))
        if effort == "max":
            entry = _ext_model_flags(model, bindings)
            return bool(entry and entry.get("supports_max"))
        return True
    if effort == "xhigh":
        return any(r.model == model and r.supports_xhigh for r in catalog)
    if effort == "max":
        return any(r.model == model and r.supports_max for r in catalog)
    return True


def fit_effort(
    model: str,
    effort: str,
    catalog: Sequence[ModelCatalog],
    bindings: Sequence[RelayProviderBinding] | None = None,
) -> str:
    """模型支持的、不超过 effort 的最高档位（与 Claude Code 对不支持档位的处理一致）。"""
    for level in reversed(EFFORT_LEVELS[: EFFORT_LEVELS.index(effort) + 1]):
        if supports_effort(model, level, catalog, bindings):
            return level
    return effort


def known_extra_efforts(model: str) -> frozenset[str]:
    """按官方文档，模型在 high 之上还支持的档位；目录新增行时预填 supports_xhigh / supports_max。

    驱动调 CLI 前会去掉最后一个 `/` 之前的部分（`codex/`、`vllm/`），快照日期后缀也一并去掉。
    """
    name = _SNAPSHOT_SUFFIX.sub("", model.rsplit("/", 1)[-1])
    if model.startswith("antigravity/"):
        return ANTIGRAVITY_EXTRA_EFFORTS.get(name, _NONE)
    return EXTRA_EFFORTS.get(name, _NONE)


def known_effort_flags(model: str) -> dict[str, bool]:
    """目录行的 supports_xhigh / supports_max 预填值。"""
    extra = known_extra_efforts(model)
    return {"supports_xhigh": "xhigh" in extra, "supports_max": "max" in extra}


async def load_catalog(session: AsyncSession, provider: str | None = None) -> list[ModelCatalog]:
    """目录行（可按 provider 过滤），按 sort_order 降序、model 升序。relay/bots 路由复用。"""
    stmt = select(ModelCatalog)
    if provider:
        stmt = stmt.where(ModelCatalog.provider == provider)
    return catalog_sorted((await session.execute(stmt)).scalars().all())
