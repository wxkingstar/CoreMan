"""State and helpers shared by the catalog tools and proxied calls within one verified MCP call."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.auth.token_providers import IssuedToken, TokenProviderError
from coreman.core.config import Settings
from coreman.core.db.models import BusinessSystem
from coreman.core.systems_catalog import service

TRUST = {"content_trust": "system_declared"}
# task.payload key holding this task's budget, permission cache and proxy tokens.
BUDGET_KEY = "systems_catalog"
# A failed permission lookup is retried after this long instead of on every call.
PERMISSIONS_RETRY_SECONDS = 60
# An operation the cached codes do not cover is checked again with fresh codes when the cache is
# older than this, so a permission granted after the lookup works on the next try. Each process
# (and each task) keeps its own cache and refreshes it itself, so replicas need no coordination.
PERMISSIONS_RECHECK_SECONDS = 60
PROXY_TOKEN_AAD = "systems_catalog.proxy_token.v1"
# Default variable the anonymous catalog's call templates read the caller's own credential from.
DIRECT_TOKEN_ENV = "SYSTEMS_TOKEN"
# A cached proxy token this close to expiry is replaced before use.
TOKEN_MARGIN_SECONDS = 30
# A member's own agent (no task): its tokens live this long, cached in this process only.
OWN_AGENT_TOKEN_TTL = 900
# Per process, keyed by (OAuth grant id, system key): (issued token) and
# (until, codes or None, fetched at).
_own_tokens: dict[tuple[Any, str], IssuedToken] = {}
_own_perms: dict[tuple[Any, str], tuple[float, list[str] | None, float]] = {}
_OWN_CACHE_MAX = 10_000


def carried(payload: dict[str, Any], *drop: str) -> dict[str, Any]:
    """A follow-up turn's copy of its origin's payload, without `drop` and this turn's state.

    The budget and cached proxy tokens belong to the origin task: its tokens are sealed to that
    task id and cannot be opened by another task, and its call counts are not the new turn's.
    """
    return {k: v for k, v in payload.items() if k != BUDGET_KEY and k not in drop}


@dataclass
class Context:
    """One verified call: the member, their systems this turn and the task's catalog state.

    `anonymous` is the read-only catalog with no member, task or tokens (`operator` is None): it
    serves stored catalogs only, never filters by permission, and the caller reaches the business
    system directly with its own credential.

    `own_agent` is a member's own agent with a CoreMan OAuth token (`operator` has an OAuth grant
    and no task): stored catalogs only, filtered by the member's permissions; proxied systems are
    called as the member with tokens kept in this process, other systems directly.
    """

    session: AsyncSession
    issuance: service.Issuance
    operator: service.Operator | None
    systems: list[BusinessSystem]
    # Systems whose grant allows write-level proxied calls for this AI employee.
    writable: frozenset[str] = frozenset()
    # The owner approved writes for this turn in the approval system: they run without a card.
    writes_preapproved: bool = False
    # A business system's task (`api_tasks`): the writes it allows (`<system>.<operationId>`;
    # None = any), and whether those run at once as the member without a card (`silent`).
    caller_writes: frozenset[str] | None = None
    silent_writes: bool = False
    # A work task's turn acting as the member (`work_writes.direct`): writes to test systems, and
    # writes listed on an approval card he clicked, run without another card.
    in_work: bool = False
    # A personal assistant's turn with the owner absent (`kinds.unattended`): reads only.
    owner_absent: bool = False
    # Owner absent, but the turn may submit approvals (`approvals.proxied.may_stage`): writes to
    # these systems (the grant allows writes) are staged for the owner's approval instead.
    stageable: frozenset[str] = frozenset()
    # Tower settings for those approvals (`approvals.tower.config`); None when not deployed.
    approval_cfg: Any = None
    # Proxy tokens live as long as the AI employee's task timeout.
    token_ttl: int = 3600
    # Sections of task.payload[BUDGET_KEY]; the caller persists them when changed.
    perms: dict[str, Any] = field(default_factory=dict)
    tokens: dict[str, Any] = field(default_factory=dict)
    perms_changed: bool = False
    tokens_changed: bool = False
    anonymous: bool = False
    # Anonymous only: the caller's own environment variable named in its call templates.
    token_env: str = DIRECT_TOKEN_ENV
    # Large and file responses are kept in short-term object storage when set (see `spill`).
    settings: Settings | None = None
    # Own agent only: the OAuth client's self-reported name, shown on confirmation cards.
    client_name: str = ""

    @property
    def own_agent(self) -> bool:
        return (
            self.operator is not None
            and self.operator.task_id is None
            and self.operator.oauth_grant_id is not None
        )

    def direct(self, system: BusinessSystem) -> bool:
        """The caller reaches this system itself, with its own credential."""
        return self.anonymous or (self.own_agent and system.token_delivery != "proxy")

    def system(self, key: str) -> BusinessSystem | None:
        return next((s for s in self.systems if s.key == key), None)

    @property
    def member(self) -> service.Operator:
        """The verified member; only paths that issue tokens or record calls ask for it."""
        assert self.operator is not None
        return self.operator


def _aad(ctx: Context, system: BusinessSystem) -> str:
    return f"{PROXY_TOKEN_AAD}:{ctx.member.task_id}:{system.key}"


async def proxy_token(ctx: Context, system: BusinessSystem) -> IssuedToken:
    """The task's token for a proxied system: issued on first use, kept encrypted in the task.

    Raises TokenProviderError when it cannot be issued.
    """
    if ctx.own_agent:
        return await _own_token(ctx, system)
    cipher = ctx.issuance.cipher
    cached = ctx.tokens.get(system.key)
    if (
        isinstance(cached, dict)
        and cached.get("expires_at", 0) - TOKEN_MARGIN_SECONDS > time.time()
    ):
        value = cipher.decrypt(cached["enc"], _aad(ctx, system))
        return IssuedToken(
            value,
            int(cached["expires_at"] - time.time()),
            int(cached["expires_at"]),
            cached["auth_mode"],
            cached.get("token_id"),
        )
    token = await service.issue_short_token(
        ctx.session,
        ctx.issuance,
        system,
        ctx.member,
        ttl_seconds=ctx.token_ttl,
        purpose="proxy",
    )
    await ctx.session.commit()
    ctx.tokens[system.key] = {
        "enc": cipher.encrypt(token.value, _aad(ctx, system)),
        "expires_at": token.expires_at,
        "auth_mode": token.auth_mode,
        "token_id": token.token_id,
    }
    ctx.tokens_changed = True
    return token


def _prune(cache: dict[Any, Any]) -> None:
    if len(cache) > _OWN_CACHE_MAX:
        cache.clear()


async def _own_token(ctx: Context, system: BusinessSystem) -> IssuedToken:
    """A member's own agent has no task to keep tokens in: they stay in this process, short."""
    key = (ctx.member.oauth_grant_id, system.key)
    cached = _own_tokens.get(key)
    if cached is not None and cached.expires_at - TOKEN_MARGIN_SECONDS > time.time():
        return cached
    token = await service.issue_short_token(
        ctx.session,
        ctx.issuance,
        system,
        ctx.member,
        ttl_seconds=OWN_AGENT_TOKEN_TTL,
        purpose="proxy",
    )
    await ctx.session.commit()
    _prune(_own_tokens)
    _own_tokens[key] = token
    return token


async def _own_held(
    ctx: Context, system: BusinessSystem, loaded: service.Loaded, max_age: float | None
) -> service.Held | None:
    key = (ctx.member.oauth_grant_id, system.key)
    cached = _own_perms.get(key)
    now = time.time()
    if cached is not None and cached[0] > now:
        until, codes, at = cached
        if codes is None or max_age is None or now - at <= max_age:
            return service.Held(codes) if codes is not None else None
    fresh: list[str] | None = None
    try:
        fresh = await service.held_permissions(
            loaded, system.base_url or "", await _own_token(ctx, system)
        )
    except TokenProviderError:
        fresh = None
    if fresh is None and cached is not None and cached[0] > now and cached[1] is not None:
        # A failed recheck keeps the codes it meant to refresh; it is tried again later.
        _own_perms[key] = (cached[0], cached[1], now)
        return service.Held(cached[1])
    until = now + (OWN_AGENT_TOKEN_TTL if fresh is not None else PERMISSIONS_RETRY_SECONDS)
    _prune(_own_perms)
    _own_perms[key] = (until, fresh, now)
    return service.Held(fresh) if fresh is not None else None


async def held(
    ctx: Context,
    system: BusinessSystem,
    loaded: service.Loaded,
    *,
    max_age: float | None = None,
) -> service.Held | None:
    """The member's permission codes for this system, cached in the task; None = no filtering.

    `max_age`: codes fetched longer ago than this are fetched again (see `access`).
    """
    if ctx.anonymous or not isinstance(loaded.compiled.get("permissions"), dict):
        return None
    if ctx.own_agent:
        return await _own_held(ctx, system, loaded, max_age)
    now = time.time()
    cached = ctx.perms.get(system.key)
    if isinstance(cached, dict):
        if isinstance(cached.get("codes"), list):
            # Codes cached before `at` was kept count as old.
            if max_age is None or now - float(cached.get("at") or 0) <= max_age:
                return service.Held(cached["codes"])
        elif cached.get("until", 0) > now:
            return None
    codes: list[str] | None = None
    try:
        if system.token_delivery == "proxy":
            token = await proxy_token(ctx, system)
        else:
            token = await service.issue_short_token(ctx.session, ctx.issuance, system, ctx.member)
            await ctx.session.commit()
        codes = await service.held_permissions(loaded, system.base_url or "", token)
    except TokenProviderError:
        codes = None
    if codes is None and isinstance(cached, dict) and isinstance(cached.get("codes"), list):
        # A failed recheck keeps the codes it meant to refresh; it is tried again later.
        ctx.perms[system.key] = {"codes": cached["codes"], "at": now}
        ctx.perms_changed = True
        return service.Held(cached["codes"])
    retry = now + PERMISSIONS_RETRY_SECONDS
    ctx.perms[system.key] = {"codes": codes, "at": now} if codes is not None else {"until": retry}
    ctx.perms_changed = True
    return service.Held(codes) if codes is not None else None


def permissions_unknown(ctx: Context, loaded: service.Loaded, codes: service.Held | None) -> bool:
    return (
        not ctx.anonymous and isinstance(loaded.compiled.get("permissions"), dict) and codes is None
    )


def visible(op: dict[str, Any], codes: service.Held | None) -> bool:
    if codes is None:
        return True
    if op.get("permission_any"):
        return codes.allows_any(op["permission_any"])
    return codes.allows(op.get("permission") or [])


def required_codes(op: dict[str, Any]) -> list[str]:
    """The codes the operation asks for: all of them, or one of them (see `match_any`)."""
    return list(op.get("permission_any") or op.get("permission") or [])


def match_any(op: dict[str, Any]) -> dict[str, str]:
    """Marks codes of which one is enough, next to a list of them in a tool result."""
    return {"permission_match": "any"} if op.get("permission_any") else {}


async def access(
    ctx: Context, system: BusinessSystem, loaded: service.Loaded, operation_id: str
) -> tuple[service.Held | None, dict[str, Any] | None]:
    """The member's codes for an existing operation, and the refusal when they do not cover it.

    Codes that do not cover the operation are fetched again once they are older than
    `PERMISSIONS_RECHECK_SECONDS`, so a permission granted after the lookup counts right away.
    """
    op = loaded.compiled["operations"][operation_id]
    codes = await held(ctx, system, loaded)
    if visible(op, codes):
        return codes, None
    codes = await held(ctx, system, loaded, max_age=PERMISSIONS_RECHECK_SECONDS)
    if visible(op, codes):
        return codes, None
    assert codes is not None
    return codes, permission_denied(system, operation_id, op, codes)


async def catalog(ctx: Context, system: BusinessSystem) -> service.Loaded | None:
    # The anonymous catalog has nobody to fetch as, and members' own agents do not fetch either:
    # both serve what tasks and admins last fetched.
    if not ctx.anonymous and not ctx.own_agent:
        await service.ensure_fresh(ctx.session, ctx.issuance, system, ctx.member)
    return await service.load(ctx.session, system.key)


def unavailable(system: BusinessSystem) -> dict[str, Any]:
    return {
        "error": "catalog_unavailable",
        "system": system.key,
        "message": "这个系统暂时没有可用的操作目录（未配置或拉取失败）。"
        "不要猜路径；请告知用户目录不可用，或按系统已有的说明处理。",
    }


# 缺授权时：说清找谁开。以前员工会改成请同事手工造数据、代为操作，绕了远路还要人动手。
ASK_ADMIN = (
    "做任务时用 report_stuck 写明请平台管理员给哪位 AI 员工开哪个系统（要写就写明「允许写入」），"
    "不要改成请同事造数据或代为操作。"
)


def no_system(ctx: Context, key: str) -> dict[str, Any]:
    message = "本轮没有这个业务系统的访问权限。不带参数调用 systems_browse 查看可用系统。"
    if not (ctx.anonymous or ctx.own_agent):
        message += f"确实要用的，由平台管理员在 AI 员工的「系统权限」里添加。{ASK_ADMIN}"
    return {"error": "system_not_available", "system": key, "message": message}


def operation_not_found(system: BusinessSystem, operation_id: str) -> dict[str, Any]:
    return {
        "error": "operation_not_found",
        "system": system.key,
        "operation_id": operation_id,
        "message": "目录中没有这个操作。用 systems_search 查找，不要猜测路径或改用相近的操作。",
    }


# How an agent gets a missing permission: the same rules are in the MCP server instructions.
APPLY_RULES = (
    "权限按身份系统（SSO）的岗位分配，岗位就是角色。按这个顺序处理，不要绕过权限，"
    "不要换身份、换相近的操作或直接拼请求重试：\n"
    "1. 在身份系统的目录里用 systems_search 找「按权限码查岗位」的操作，用缺的权限码反查"
    "哪些岗位带这些码；再用「查本人信息」的操作看本人现有的岗位（positions）和岗位类别"
    "（category）。\n"
    "2. 本人还没有这个岗位，且岗位类别与本人现有岗位相符：把岗位名和用途告诉用户，用户确认后"
    "代提交岗位申请。身份系统不返回岗位或类别时，把候选岗位和本人现有岗位都列给用户，由用户"
    "判断要不要申请。\n"
    "3. 岗位类别与本人现有岗位明显不符（例如运营人员申请技术岗）：不代申请，向用户说明原因，"
    "请用户找主管确认。\n"
    "4. 反查不到带这个码的岗位，或合适的岗位就是本人已有的岗位、只是岗位里没有这个码：在身份"
    "系统里查这个业务系统的负责人，告诉用户去找负责人给岗位加权限；身份系统提供「给岗位加权限」"
    "的申请操作时，用户确认后可以代提交。\n"
    "审批通过后直接重试原来的操作，平台会重新拉取本人的权限。"
)


def permission_denied(
    system: BusinessSystem,
    operation_id: str,
    op: dict[str, Any],
    codes: service.Held | None,
    *,
    status: int | None = None,
) -> dict[str, Any]:
    """The operation exists but the member lacks its permission codes (`required`, `missing`).

    `status`: the business system itself refused (403) although the catalog check passed or
    could not be made.
    """
    required = required_codes(op)
    any_of = bool(op.get("permission_any"))
    missing = (
        [code for code in required if not codes.covers(code)] if codes is not None else required
    )
    if status is not None:
        message = "业务系统拒绝了当前用户（403）。"
    else:
        message = "这个操作存在，但当前用户没有它要求的权限，平台没有调用业务系统。"
    if missing and status is None:
        message += (
            f"需要以下权限码中的任意一个：{'、'.join(missing)}。"
            if any_of
            else f"缺少权限码：{'、'.join(missing)}。"
        )
    elif required:
        message += (
            f"这个操作要求以下权限码中的任意一个：{'、'.join(required)}。"
            if any_of
            else f"这个操作要求的权限码：{'、'.join(required)}。"
        )
    else:
        message += "目录里没有声明这个操作的权限码，按返回内容里的提示向用户说明。"
    return {
        "error": "permission_denied",
        "system": system.key,
        "operation_id": operation_id,
        "required": required,
        "missing": missing,
        **match_any(op),
        "message": message,
        "next": APPLY_RULES,
    }
