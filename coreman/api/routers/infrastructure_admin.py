"""系统授权与基础设施凭证管理；所有密钥只在创建或轮换时返回一次。"""

from __future__ import annotations

import secrets
import uuid
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator
from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, current_user, get_session
from coreman.api.errors import ApiError, forbidden, not_found
from coreman.api.infra_auth import INFRA_SCOPES, RETIRED_INFRA_SCOPES
from coreman.api.pagination import PageParams, paginate
from coreman.api.permissions import require_roles
from coreman.api.routers.bots import load_bot, member_ids_of
from coreman.api.routers.systems_catalog import refresh_as
from coreman.api.security import verify_csrf
from coreman.api.system_grants import apply_grants, current_grants, lock_bot
from coreman.api.versioning import require_if_match, set_etag
from coreman.core.api_tasks import groups as api_groups
from coreman.core.api_tasks import service as api_task_service
from coreman.core.api_tasks.tokens import TokenError
from coreman.core.assistants.extensions import personal_systems
from coreman.core.audit import diff_dict, record_audit
from coreman.core.auth.system_access import RESERVED_SYSTEM_KEYS, granted_systems
from coreman.core.auth.tokens import active_key, public_keys
from coreman.core.bots.events import notify_bot_changed
from coreman.core.bots.permissions import is_bot_admin
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    Bot,
    BotSkill,
    BotSystemGrant,
    BusinessSystem,
    GlobalSkill,
    JwtKey,
    RelayServer,
    RuntimeNode,
    Skill,
    SystemCatalog,
    User,
)
from coreman.core.db.models.infrastructure import PROXY_LIMITS
from coreman.core.knowledge import installation as installs
from coreman.core.knowledge.skill_policy import McpSso
from coreman.core.personal_credentials.browser_secret import internal_host, secrets_key_aad
from coreman.core.relay.models import backend_of
from coreman.core.systems_catalog import policy as catalog_policy
from coreman.core.systems_catalog import service as catalog_service
from coreman.core.systems_catalog.compiler import same_origin
from coreman.core.systems_catalog.proxy import CONFIRMED_RISKS
from coreman.core.timeutils import utcnow

router = APIRouter(
    prefix="/api/admin", tags=["infrastructure"], dependencies=[Depends(verify_csrf)]
)
public_router = APIRouter(tags=["jwks"])
MANAGERS = require_roles("ai_committee", "platform_admin")
ADMINS = require_roles("platform_admin")


class SystemIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=5000)
    base_url: str | None = Field(default=None, max_length=2048)
    openapi_url: str | None = Field(default=None, max_length=2048)
    # openapi_url 的旧名，本版本仍接受；两者都给时以 openapi_url 为准。
    sitemap_url: str | None = Field(default=None, max_length=2048, exclude=True)
    token_provider: str = Field(default="builtin", min_length=1, max_length=100)
    # env：令牌下发到运行环境；proxy：只经平台代理调用（systems_call），令牌不进运行环境；
    # mcp：系统是一个 MCP 服务（mcp_url），运行时每轮带着发言者令牌挂载。
    token_delivery: Literal["env", "proxy", "mcp"] = "env"
    mcp_url: str | None = Field(default=None, max_length=2048)
    # MCP 系统浏览器取密票据接口的地址（服务端调用，一般是集群内地址）；更新时不传沿用库里的值。
    browser_secrets_url: str | None = Field(default=None, max_length=2048)
    # 这些接口要求的服务密钥：只写不读（响应只说有没有设置）；不传沿用，传空串清除。
    browser_secrets_key: str | None = Field(default=None, max_length=512, exclude=True, repr=False)
    # 授权给机器人时自动安装的技能；要能不经审批、不填参数直接装上。
    companion_skill_id: uuid.UUID | None = None
    token_audience: str | None = Field(default=None, max_length=2048)
    access_test_url: str | None = Field(default=None, max_length=2048)
    enabled: bool = True
    # 更新时不传环境则沿用库里的值。
    environment: Literal["production", "sand", "test"] = "production"
    sort_order: int = 0
    default_for_all_bots: bool = False
    # 空列表 = 显式白名单且暂无机器人；null = 对全部机器人开放，必须由管理员明确选择。
    # 缺省按空白名单处理：bot 管理员能控制提示词与 env，而平台会把发言者令牌注入其 CLI，
    # 新系统不能在没人确认的情况下对所有机器人开放。
    allowed_bot_ids: list[uuid.UUID] | None = Field(default_factory=list, max_length=500)
    # 平台代理的批量与调用上限，范围见 PROXY_LIMITS；更新时不传沿用库里的值。
    batch_write_max: int = Field(default=PROXY_LIMITS["batch_write_max"][0])
    batch_destructive_max: int = Field(default=PROXY_LIMITS["batch_destructive_max"][0])
    proxy_calls_per_turn: int = Field(default=PROXY_LIMITS["proxy_calls_per_turn"][0])
    batch_interval_ms: int = Field(default=PROXY_LIMITS["batch_interval_ms"][0])
    # 系统自带审批：契约里声明 approval: system 的 write 操作不再发确认卡；更新时不传沿用库里的值。
    own_approval: bool = False
    # 测试环境写入也要确认：任务里写测试系统本来直接执行，打开后仍发确认卡；更新时不传沿用库里的值。
    test_write_confirm: bool = False

    @field_validator(*PROXY_LIMITS)
    @classmethod
    def within_limits(cls, value: int, info: ValidationInfo) -> int:
        _default, low, high = PROXY_LIMITS[str(info.field_name)]
        if not low <= value <= high:
            raise ValueError(f"须在 {low} 到 {high} 之间")
        return value

    @field_validator(
        "token_audience",
        "access_test_url",
        "openapi_url",
        "sitemap_url",
        "mcp_url",
        "browser_secrets_url",
        mode="before",
    )
    @classmethod
    def normalize_optional(cls, value: Any) -> Any:
        return value.strip() or None if isinstance(value, str) else value

    @model_validator(mode="after")
    def legacy_openapi_url(self) -> SystemIn:
        if "openapi_url" not in self.model_fields_set and "sitemap_url" in self.model_fields_set:
            self.openapi_url = self.sitemap_url
            self.model_fields_set.add("openapi_url")
        return self

    @field_validator("browser_secrets_key")
    @classmethod
    def valid_secrets_key(cls, value: str | None) -> str | None:
        if value and (value != value.strip() or any(c.isspace() or ord(c) < 32 for c in value)):
            raise ValueError("取密接口密钥不能包含空白或控制字符")
        return value

    def row_values(self) -> dict[str, Any]:
        """写库的字段：旧列 sitemap_url 与 openapi_url 同值，滚动升级中的旧进程读到的也一样。"""
        values = self.model_dump()
        values["sitemap_url"] = values["openapi_url"]
        return values

    @field_validator("base_url", "openapi_url", "sitemap_url", "access_test_url")
    @classmethod
    def valid_url(cls, value: str | None) -> str | None:
        if value:
            url = urlsplit(value)
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username
                or url.password
            ):
                raise ValueError("请输入不带凭证的 HTTP(S) 地址")
        return value

    @field_validator("mcp_url")
    @classmethod
    def valid_mcp_url(cls, value: str | None) -> str | None:
        if value:
            url = urlsplit(value)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username
                or url.password
                or url.fragment
                or any(c.isspace() for c in value)
            ):
                raise ValueError("MCP 地址须为不带凭证和片段的 HTTPS 地址")
        return value

    @field_validator("browser_secrets_url")
    @classmethod
    def valid_secrets_url(cls, value: str | None) -> str | None:
        # 服务密钥与本人令牌都走这条连接：只有集群内 Service 名可以用 HTTP，其余必须 HTTPS。
        if value:
            url = urlsplit(value)
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
                or any(c.isspace() for c in value)
            ):
                raise ValueError("取密接口地址须为不带凭证、查询串和片段的 HTTP(S) 地址")
            if url.scheme == "http" and not internal_host(url.hostname):
                raise ValueError("取密接口地址须为 HTTPS；只有集群内 Service 名（.svc）可以用 HTTP")
        return value


class SystemCreate(SystemIn):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,49}$")

    @field_validator("key")
    @classmethod
    def not_reserved(cls, value: str) -> str:
        if value in RESERVED_SYSTEM_KEYS:
            raise ValueError("该标识为平台保留（与 CoreMan 自身令牌的 audience 冲突），请换一个")
        return value


class GrantsIn(BaseModel):
    system_keys: list[str] = Field(max_length=100)
    # 允许平台代理执行 write 级操作的系统，须是 system_keys 的子集；省略时保留原设置。
    write_keys: list[str] | None = Field(default=None, max_length=100)
    comment: str = Field(default="", max_length=2000)


class ClientIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=list, max_length=20)
    # `tasks` 接口组能驱动的 AI 员工；省略时保留原设置（旧前端不带这个字段）。
    bot_ids: list[uuid.UUID] | None = Field(default=None, max_length=200)
    # `tasks` 接口组里允许静默执行的写操作（`<业务系统标识>.<operationId>`）；省略时保留原设置。
    silent_writes: list[str] | None = Field(default=None, max_length=200)
    # `work_tasks` 接口组能以谁的名义建任务；省略时保留原设置。
    task_creator_ids: list[uuid.UUID] | None = Field(default=None, max_length=200)
    enabled: bool = True

    @field_validator("silent_writes")
    @classmethod
    def valid_silent_writes(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        try:
            return sorted({api_task_service.parse_write_ref(item) for item in value})
        except TokenError as exc:
            raise ValueError(exc.message) from None

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("scopes")
    @classmethod
    def valid_scopes(cls, value: list[str]) -> list[str]:
        # 已下线的接口组静默丢弃：旧客户端回传原有勾选时不能因此保存失败。
        current = set(value) - RETIRED_INFRA_SCOPES
        if not current <= INFRA_SCOPES:
            raise ValueError("包含未知接口组")
        return sorted(current)


class ClientCreate(ClientIn):
    app_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{2,128}$")
    secret: str | None = Field(default=None, min_length=32, max_length=512)


def system_out(row: BusinessSystem) -> dict[str, Any]:
    return {
        key: getattr(row, key)
        for key in (
            "key",
            "name",
            "description",
            "base_url",
            "openapi_url",
            "token_delivery",
            "mcp_url",
            "browser_secrets_url",
            "companion_skill_id",
            "managed_mcp_skill_id",
            "token_provider",
            "token_audience",
            "access_test_url",
            "enabled",
            "environment",
            "sort_order",
            "default_for_all_bots",
            "allowed_bot_ids",
            *PROXY_LIMITS,
            "own_approval",
            "test_write_confirm",
            "version",
        )
    } | {
        "sitemap_url": row.openapi_url,
        # 取密接口密钥只写不读：只说有没有设置。
        "browser_secrets_key_set": bool(row.browser_secrets_key_enc),
    }


def apply_secrets_key(
    request: Request,
    body: SystemIn,
    key: str,
    values: dict[str, Any],
    current: str | None,
    current_url: str | None = None,
) -> str | None:
    """写库的取密接口密钥（密文）：不传沿用，传空串清除，传值时重新加密。返回审计用的变化。

    不再是 MCP 交付时一并清掉（取密接口只用于 MCP 系统）；
    地址改了而没有同时给新密钥时清掉旧密钥：免得把密钥发给一个新地址。
    """
    if "browser_secrets_key" not in body.model_fields_set:
        if values["token_delivery"] != "mcp":
            values["browser_secrets_key_enc"] = None
            return "cleared" if current else None
        if current and values.get("browser_secrets_url") != current_url:
            values["browser_secrets_key_enc"] = None
            return "cleared_url_changed"
        values["browser_secrets_key_enc"] = current
        return None
    if body.browser_secrets_key:
        values["browser_secrets_key_enc"] = request.app.state.cipher.encrypt(
            body.browser_secrets_key, secrets_key_aad(key)
        )
        return "set"
    values["browser_secrets_key_enc"] = None
    return "cleared" if current else None


def client_out(row: ApiClient) -> dict[str, Any]:
    return {
        "app_key": row.app_key,
        "name": row.name,
        # 旧数据里可能还存着已下线的接口组，读取时不展示也不报错。
        "scopes": [scope for scope in row.scopes if scope in INFRA_SCOPES],
        "bot_ids": [str(bot_id) for bot_id in row.bot_ids or []],
        "silent_writes": list(row.silent_writes or []),
        "task_creator_ids": [str(user_id) for user_id in row.task_creator_ids or []],
        "enabled": row.enabled,
        "version": row.version,
        "last_used_at": row.last_used_at,
        "has_secret": True,
    }


async def persist(session: AsyncSession, *, commit: bool = False) -> None:
    try:
        if commit:
            await session.commit()
        else:
            await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise ApiError(409, 409, "记录已存在或关联数据已变化，请刷新后重试") from exc


async def audit(
    session: AsyncSession,
    request: Request,
    user: User,
    action: str,
    kind: str,
    target: str,
    diff: dict[str, Any] | None = None,
) -> None:
    await record_audit(
        session,
        action=action,
        actor_id=user.id,
        actor_login=user.login_name,
        target_type=kind,
        target_id=target,
        diff=diff,
        ip=client_ip(request),
    )


async def check_bots(session: AsyncSession, ids: list[uuid.UUID] | None) -> None:
    if ids:
        found = set((await session.execute(select(Bot.id).where(Bot.id.in_(ids)))).scalars())
        if set(ids) != found:
            raise ApiError(422, 422, "白名单包含不存在的机器人")


def validate_provider_settings(
    request: Request, values: dict[str, Any], previous: str | None = None
) -> None:
    if values.get("token_audience") in RESERVED_SYSTEM_KEYS:
        raise ApiError(422, 422, "令牌受众为平台保留标识")
    provider = values["token_provider"]
    configured = request.app.state.settings.business_token_providers
    if provider != "builtin" and provider != previous and provider not in configured:
        raise ApiError(422, 422, "未知令牌签发方")
    openapi_url = values.get("openapi_url")
    if openapi_url and (
        not same_origin(openapi_url, values["base_url"] or "") or urlsplit(openapi_url).fragment
    ):
        raise ApiError(422, 422, "OpenAPI 地址必须与系统地址同源且不含片段")
    test_url = values["access_test_url"]
    if test_url:
        base = urlsplit(values["base_url"] or "")
        probe = urlsplit(test_url)
        try:
            base_origin = (
                base.scheme,
                base.hostname,
                base.port or (443 if base.scheme == "https" else 80),
            )
            probe_origin = (
                probe.scheme,
                probe.hostname,
                probe.port or (443 if probe.scheme == "https" else 80),
            )
        except ValueError as exc:
            raise ApiError(422, 422, "无效端口") from exc
        if not base.hostname or base_origin != probe_origin or probe.fragment:
            raise ApiError(422, 422, "测试地址必须与系统地址同源且不含片段")


async def validate_delivery(session: AsyncSession, values: dict[str, Any]) -> None:
    if values["token_delivery"] == "mcp":
        if not values.get("mcp_url"):
            raise ApiError(422, 422, "MCP 系统必须填写 MCP 地址")
        if values.get("openapi_url"):
            raise ApiError(422, 422, "MCP 系统不使用 OpenAPI 操作目录")
    elif values.get("mcp_url"):
        raise ApiError(422, 422, "只有 MCP 交付的系统可以填写 MCP 地址")
    if (values.get("browser_secrets_url") or values.get("browser_secrets_key_enc")) and values[
        "token_delivery"
    ] != "mcp":
        raise ApiError(422, 422, "只有 MCP 交付的系统可以填写取密接口地址与密钥")
    skill_id = values.get("companion_skill_id")
    if skill_id:
        # 默认授权所有机器人的系统没有授权动作，配套技能无从自动安装。
        if values.get("default_for_all_bots"):
            raise ApiError(422, 422, "默认授权所有机器人的系统不能设置配套技能")
        problem = installs.companion_problem(await session.get(Skill, skill_id))
        if problem:
            raise ApiError(422, 422, problem)


async def validate_proxy(
    session: AsyncSession, values: dict[str, Any], row: BusinessSystem | None
) -> None:
    """切到平台代理前确认调得通：代理系统没有可用的操作目录时，AI 员工只会被告知「无法调用」。

    只拦这次保存造成的坏状态（`row` 是保存前的系统，新建时为 None）；改回 env / mcp 不设门槛。
    """
    if values["token_delivery"] != "proxy":
        return
    if not values.get("openapi_url"):
        # 保存前就是没有 OpenAPI 地址的代理系统：照常让它改别的字段。
        if row is not None and row.token_delivery == "proxy" and not row.openapi_url:
            return
        raise ApiError(
            422,
            422,
            "平台代理的系统必须填写 OpenAPI 地址：AI 员工只能按操作目录经平台调用，"
            "没有目录就完全调用不了。请先填写 OpenAPI 地址、确认操作目录拉取成功后再改为平台代理；"
            "还没有 OpenAPI 描述的系统请保留原来的交付方式",
        )
    if row is None or row.token_delivery == "proxy":
        return
    # 这次同时改了地址的，目录要保存后才重新拉取，此刻的状态说明不了什么。
    if (row.base_url, row.openapi_url) != (values.get("base_url"), values["openapi_url"]):
        return
    catalog = await session.get(SystemCatalog, row.key)
    if (
        catalog is not None
        and catalog.status == "error"
        and catalog.error != catalog_service.PENDING
    ):
        raise ApiError(
            409,
            409,
            f"操作目录当前不可用（{catalog.error}），改为平台代理后 AI 员工将无法调用这个系统。"
            "请先让业务系统修好 OpenAPI 描述，在系统页刷新操作目录"
            f"（或 coreman systems refresh {row.key}），目录可用后再切换",
        )


def delivery_scope(user: User) -> ColumnElement[bool]:
    return Bot.enabled & or_(Bot.kind == "standard", Bot.owner_id == user.id)


async def delivery_rows(
    session: AsyncSession, user: User, mode: str | None
) -> list[dict[str, Any]]:
    """系统 × 能用它的 AI 员工（只看已启用的员工）。

    保留原授权来源，补上本人助理无需单独授权即可使用的系统 MCP。
    别人的个人助理不列：助理记录只对所有者可见，管理员也不例外。
    """
    bots = list(
        await session.scalars(select(Bot).where(delivery_scope(user)).order_by(Bot.bot_key))
    )
    relays = {
        relay.id: relay
        for relay in await session.scalars(
            select(RelayServer).where(RelayServer.id.in_([bot.relay_server_id for bot in bots]))
        )
    }
    nodes = {
        node.id: node
        for node in await session.scalars(
            select(RuntimeNode).where(
                RuntimeNode.id.in_([relay.runtime_node_id for relay in relays.values()])
            )
        )
    }
    writes = {
        (bot_id, key): allowed
        for bot_id, key, allowed in await session.execute(
            select(BotSystemGrant.bot_id, BotSystemGrant.system_key, BotSystemGrant.allow_write)
        )
    }
    found: list[tuple[BusinessSystem, dict[str, Any]]] = []
    for bot in bots:
        relay = relays.get(bot.relay_server_id) if bot.relay_server_id else None
        node = nodes.get(relay.runtime_node_id) if relay and relay.runtime_node_id else None
        # 与 `catalog_policy.mount_for` 同一判断：节点在用，且该员工的后端声明了目录能力。
        catalog_runtime = (
            relay is not None
            and node is not None
            and node.is_active
            and catalog_policy.runtime_supported(
                node.capabilities, backend_of(bot.model, relay.model_provider)
            )
        )
        systems = await granted_systems(session, bot.id)
        granted = {system.key for system in systems}
        if bot.kind == "assistant" and mode in (None, "mcp"):
            systems.extend(
                s for s in await personal_systems(session, bot.id) if s.key not in granted
            )
        for system in systems:
            if mode and system.token_delivery != mode:
                continue
            allow_write = writes.get((bot.id, system.key))
            source = "default" if allow_write is None else "grant"
            found.append(
                (
                    system,
                    {
                        "system_key": system.key,
                        "system_name": system.name,
                        "token_delivery": system.token_delivery,
                        "bot_id": str(bot.id),
                        "bot_key": bot.bot_key,
                        "bot_name": bot.name,
                        "source": source if system.key in granted else "automatic",
                        "allow_write": bool(allow_write),
                        "runtime_node": node.name if node else None,
                        "catalog_runtime": catalog_runtime,
                        "unprompted_system_tokens": bot.unprompted_system_tokens,
                    },
                )
            )
    found.sort(key=lambda pair: (pair[0].sort_order, pair[0].key, pair[1]["bot_key"]))
    return [row for _, row in found]


def delivery_audit(values: dict[str, Any]) -> dict[str, Any]:
    skill_id = values.get("companion_skill_id")
    return {
        "mcp_url": values.get("mcp_url"),
        "browser_secrets_url": values.get("browser_secrets_url"),
        "companion_skill_id": str(skill_id) if skill_id else None,
    }


@router.get("/token-providers")
async def list_token_providers(request: Request, user: User = Depends(MANAGERS)) -> dict[str, Any]:
    providers = request.app.state.settings.business_token_providers
    return {
        "code": 0,
        "data": [{"id": "builtin", "max_token_ttl_seconds": None}]
        + [
            {"id": name, "max_token_ttl_seconds": config.max_token_ttl_seconds}
            for name, config in sorted(providers.items())
        ],
    }


@router.get("/systems")
async def list_systems(
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
    page: PageParams = Depends(),
    environment: Literal["production", "sand", "test"] | None = None,
) -> dict[str, Any]:
    """不带 environment 时列出全部（旧管理台和其他调用方照旧）。"""
    query = select(BusinessSystem).order_by(BusinessSystem.sort_order, BusinessSystem.key)
    if environment:
        query = query.where(BusinessSystem.environment == environment)
    data = await paginate(session, query, page)
    data["items"] = [system_out(row) for row in data["items"]]
    return {"code": 0, "data": data}


@router.post("/systems", status_code=201)
async def create_system(
    body: SystemCreate,
    request: Request,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if await session.get(BusinessSystem, body.key):
        raise ApiError(409, 409, "系统标识已存在")
    await check_bots(session, body.allowed_bot_ids)
    values = body.row_values()
    key_change = apply_secrets_key(request, body, body.key, values, None)
    validate_provider_settings(request, values)
    await validate_delivery(session, values)
    await validate_proxy(session, values, None)
    row = BusinessSystem(**values)
    session.add(row)
    await persist(session)
    await audit(
        session,
        request,
        user,
        "system.create",
        "system",
        row.key,
        {
            field: [None, value]
            for field, value in (
                {
                    field: getattr(row, field)
                    for field in (
                        "token_provider",
                        "token_delivery",
                        "token_audience",
                        "access_test_url",
                        "environment",
                    )
                }
                | delivery_audit(values)
                | ({"browser_secrets_key": key_change} if key_change else {})
            ).items()
            if value is not None
        },
    )
    await persist(session, commit=True)
    catalog = await catalog_after_save(request, session, user, row)
    return {"code": 0, "data": {**system_out(row), "catalog": catalog}}


async def catalog_after_save(
    request: Request, session: AsyncSession, user: User, row: BusinessSystem
) -> dict[str, Any] | None:
    """保存后立即拉取一次目录。拉取失败不影响保存，结果写在目录状态里返回给管理台。"""
    if not row.openapi_url or not row.base_url:
        return None
    try:
        return await refresh_as(request, session, user, row)
    except ApiError as exc:
        return {"status": "skipped", "error": exc.message}


@router.put("/systems/{key}")
async def update_system(
    key: str,
    body: SystemIn,
    request: Request,
    response: Response,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = (
        await session.execute(
            select(BusinessSystem).where(BusinessSystem.key == key).with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise not_found("系统不存在")
    require_if_match(request, row.version)
    await check_bots(session, body.allowed_bot_ids)
    values = body.row_values()
    catalog_source = (row.base_url, row.openapi_url)
    provider_fields = ("token_provider", "token_delivery", "token_audience", "access_test_url")
    # 旧管理台不认识 MCP 两项、环境和代理上限，不传时沿用库里的值。
    for field in (
        *provider_fields,
        "mcp_url",
        "browser_secrets_url",
        "companion_skill_id",
        "environment",
        *PROXY_LIMITS,
        "own_approval",
        "test_write_confirm",
    ):
        if field not in body.model_fields_set:
            values[field] = getattr(row, field)
    # 管理台没有取密接口的字段：从 MCP 改成别的交付方式时清掉旧值，否则下面的校验会一直拦住保存。
    if values["token_delivery"] != "mcp" and "browser_secrets_url" not in body.model_fields_set:
        values["browser_secrets_url"] = None
    key_change = apply_secrets_key(
        request, body, key, values, row.browser_secrets_key_enc, row.browser_secrets_url
    )
    validate_provider_settings(request, values, row.token_provider)
    await validate_delivery(session, values)
    await validate_proxy(session, values, row)
    audited = (*provider_fields, "environment", *PROXY_LIMITS, "own_approval", "test_write_confirm")
    provider_diff = diff_dict(
        {field: getattr(row, field) for field in audited}
        | delivery_audit(
            {
                "mcp_url": row.mcp_url,
                "browser_secrets_url": row.browser_secrets_url,
                "companion_skill_id": row.companion_skill_id,
            }
        ),
        {field: values[field] for field in audited} | delivery_audit(values),
    )
    for field, value in values.items():
        setattr(row, field, value)
    # 白名单变窄时实际删除授权，之后放开也不会悄悄恢复历史授权。
    removed: list[uuid.UUID] = []
    if body.allowed_bot_ids is not None:
        removed = list(
            (
                await session.execute(
                    delete(BotSystemGrant)
                    .where(
                        BotSystemGrant.system_key == key,
                        BotSystemGrant.bot_id.not_in(body.allowed_bot_ids),
                    )
                    .returning(BotSystemGrant.bot_id)
                )
            ).scalars()
        )
    # 回收的授权记在审计日志里（原先写入的 system_grant_audit 表没有读者，已弃用）。
    diff = {"granted_bot_ids": [sorted(str(b) for b in removed), []]} if removed else None
    # 取密接口密钥本身不进审计：只记设置或清除。
    key_diff: dict[str, Any] = {"browser_secrets_key": [None, key_change]} if key_change else {}
    diff = {**(diff or {}), **provider_diff, **key_diff} or None
    await audit(session, request, user, "system.update", "system", key, diff)
    await persist(session, commit=True)
    set_etag(response, row.version)
    catalog = (
        await catalog_after_save(request, session, user, row)
        if (row.base_url, row.openapi_url) != catalog_source
        else None
    )
    return {"code": 0, "data": {**system_out(row), "catalog": catalog}}


class DetachMcpIn(BaseModel, extra="forbid"):
    bot_ids: list[uuid.UUID] = Field(min_length=1)
    skill_revision: int
    description: str = Field(min_length=1, max_length=5000)


@router.post("/systems/{key}/detach-mcp")
async def detach_mcp(
    key: str,
    body: DetachMcpIn,
    request: Request,
    user: User = Depends(ADMINS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """升级完所有 worker 后，将原授权和配套说明原子地转为独立 MCP 安装。"""
    # 与修改员工授权一致，先锁员工，再锁系统。必须与管理员刚核对过的名单完全一致。
    bots = list(
        await session.scalars(
            select(Bot).where(Bot.id.in_(body.bot_ids)).order_by(Bot.id).with_for_update()
        )
    )
    system = await session.get(BusinessSystem, key, with_for_update=True)
    if system is None:
        raise not_found("系统不存在")
    require_if_match(request, system.version)
    if (
        not system.enabled
        or system.token_delivery != "mcp"
        or system.token_provider != "sso"
        or not system.mcp_url
        or not system.companion_skill_id
        or system.default_for_all_bots
        or system.allowed_bot_ids is not None
        or "sso" not in request.app.state.settings.business_token_providers
    ):
        raise ApiError(409, 409, "只支持按员工授权、未限定名单且有配套说明的 SSO MCP 系统")
    skill = await session.get(Skill, system.companion_skill_id, with_for_update=True)
    if (
        not skill
        or skill.revision != body.skill_revision
        or skill.install_type != "git"
        or await session.get(GlobalSkill, skill.id) is not None
        or installs.companion_problem(skill)
        or await session.scalar(
            select(BusinessSystem.key).where(
                BusinessSystem.key != key, BusinessSystem.companion_skill_id == skill.id
            )
        )
    ):
        raise ApiError(409, 409, "请检查配套 Git 技能的版本、安装条件及其他系统的引用")
    try:
        config = McpSso(url=system.mcp_url, audience=system.token_audience or key).model_dump()
    except ValueError:
        raise ApiError(422, 422, "请检查 SSO MCP 地址及受众") from None
    # 只迁移盘点范围内的完整名单。停用员工和别人的助理保留原授权。
    existing = (
        await session.execute(
            select(BotSystemGrant, delivery_scope(user))
            .join(Bot, Bot.id == BotSystemGrant.bot_id)
            .where(BotSystemGrant.system_key == key)
            .with_for_update(of=BotSystemGrant)
        )
    ).all()
    grants = [g for g, visible in existing if visible]
    retained = sorted(g.bot_id for g, visible in existing if not visible)
    if sorted(grant.bot_id for grant in grants) != sorted(body.bot_ids) or any(
        grant.allow_write for grant in grants
    ):
        raise ApiError(409, 409, "授权名单变化或含写权限，未迁移任何员工")
    rows = {
        row.bot_id: row
        for row in await session.scalars(
            select(BotSkill)
            .where(BotSkill.skill_id == skill.id, BotSkill.bot_id.in_(body.bot_ids))
            .with_for_update()
        )
    }
    if any(row.status in ("installing", "pending_approval") for row in rows.values()):
        raise ApiError(409, 409, "配套技能还有安装或审批在途，请稍后再试")
    for previous in rows.values():
        if previous.installed_by_system == key:
            previous.installed_by_system = None
    missing_guides = []
    for grant in grants:
        row = rows.get(grant.bot_id)
        if not row:
            row = BotSkill(bot_id=grant.bot_id, skill_id=skill.id)
            session.add(row)
        if row.status != "installed":
            # 原来有系统权限但没有说明的员工也保留 MCP。不要假装已下发 Git 文件。
            missing_guides.append(str(grant.bot_id))
            row.installed_at, row.version = utcnow(), None
            row.effective_env_enc = row.security_prompt = None
        row.status, row.error_message, row.mcp_sso = "installed", None, config
        row.version = None
        await session.delete(grant)
        await notify_bot_changed(session, grant.bot_id)
    skill.install_type, skill.mcp_sso, skill.description = "mcp", config, body.description
    skill.external_repo_url, skill.version = None, None
    # 保留管理配置，仅名单外的存量授权沿用原入口。
    system.companion_skill_id, system.managed_mcp_skill_id = None, skill.id
    system.allowed_bot_ids = retained
    ids = sorted(str(grant.bot_id) for grant in grants)
    for bot in bots:
        bot.version += 1
    await audit(
        session,
        request,
        user,
        "system.detach_mcp",
        "system",
        key,
        {
            "granted_bot_ids": [ids, []],
            "mcp_skill_id": [None, str(skill.id)],
            "companion_skill_id": [str(skill.id), None],
            "allowed_bot_ids": [None, [str(i) for i in retained]],
        },
    )
    await persist(session, commit=True)
    return {
        "code": 0,
        "data": {"migrated": len(ids), "bot_ids": ids, "missing_guides": missing_guides},
    }


@router.delete("/systems/{key}")
async def delete_system(
    key: str,
    request: Request,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = await session.get(BusinessSystem, key)
    if row is None:
        raise not_found("系统不存在")
    require_if_match(request, row.version)
    await session.delete(row)
    # 已随系统装上的技能留给机器人，改按手动安装处理。
    await session.execute(
        update(BotSkill).where(BotSkill.installed_by_system == key).values(installed_by_system=None)
    )
    await audit(session, request, user, "system.delete", "system", key)
    await persist(session, commit=True)
    return {"code": 0, "data": None}


@router.get("/system-delivery")
async def list_delivery(
    mode: Literal["env", "proxy", "mcp"] | None = None,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """盘点各系统的令牌交付方式和用得到它的 AI 员工：切换交付方式前看影响面。"""
    return {"code": 0, "data": await delivery_rows(session, user, mode)}


@router.get("/bots/{bot_id}/system-grants")
async def get_grants(
    bot_id: uuid.UUID,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    bot = await load_bot(session, bot_id)
    if not is_bot_admin(user, bot, await member_ids_of(session, bot_id)):
        raise forbidden()
    keys, writes = await current_grants(session, bot_id)
    return {
        "code": 0,
        "data": {
            "system_keys": keys,
            "write_keys": writes,
            "version": bot.version,
            "is_assistant": bot.kind == "assistant",
        },
    }


@router.put("/bots/{bot_id}/system-grants")
async def put_grants(
    bot_id: uuid.UUID,
    body: GrantsIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    bot = await load_bot(session, bot_id)
    if not is_bot_admin(user, bot, await member_ids_of(session, bot_id)):
        raise forbidden()
    # 先锁机器人行并读回最新版本号再核对 If-Match：读出之后别处改过的，这里能看出来。
    await lock_bot(session, bot)
    require_if_match(request, bot.version)
    keys, writes = await apply_grants(
        session,
        request,
        user,
        bot,
        keys=body.system_keys,
        write_keys=body.write_keys,
        comment=body.comment,
    )
    await persist(session, commit=True)
    return {
        "code": 0,
        "data": {
            "system_keys": keys,
            "write_keys": writes,
            "version": bot.version,
            "is_assistant": bot.kind == "assistant",
        },
    }


async def sync_companions(
    session: AsyncSession,
    request: Request,
    user: User,
    bot: Bot,
    granted: list[BusinessSystem],
    before: set[str],
    removed: set[str],
) -> tuple[list[str], list[str]]:
    """新授权的系统装上配套技能，撤销的系统卸掉随它装上的技能。返回两边的技能 id。

    仍被其他已授权系统用作配套的技能不卸载。
    """
    if bot.kind == "assistant":
        # 系统授权不附带安装权，个人助理的配套技能只由全局发布。
        return [], []
    installed: list[str] = []
    for system in granted:
        if system.key in before or system.companion_skill_id is None:
            continue
        skill = await session.get(Skill, system.companion_skill_id)
        if skill is None:
            continue
        if await installs.install_companion(
            session,
            request.app.state.cipher,
            bot=bot,
            skill=skill,
            actor=user,
            system_key=system.key,
        ):
            installed.append(str(skill.id))
    uninstalled: list[str] = []
    if removed:
        rows = list(
            await session.scalars(
                select(BotSkill).where(
                    BotSkill.bot_id == bot.id,
                    BotSkill.installed_by_system.in_(removed),
                    BotSkill.status != "uninstalled",
                )
            )
        )
        still_needed = {s.companion_skill_id for s in granted}
        for row in rows:
            if row.skill_id in still_needed:
                continue
            # 同时是全局技能的，只去掉系统来源，留给全局技能管。
            if row.installed_globally:
                row.installed_by_system = None
                continue
            await installs.uninstall(session, bot, row, user)
            uninstalled.append(str(row.skill_id))
    return installed, uninstalled


async def check_silent_writes(session: AsyncSession, refs: list[str] | None) -> None:
    """静默清单里的每一项：业务系统存在、经平台代理；目录可用时操作要在目录里且不是读操作。

    目录暂时拉不到时不拦：目录恢复前这一项本来也调不到。"""
    for ref in refs or []:
        system_key, _, operation_id = ref.partition(".")
        system = await session.get(BusinessSystem, system_key)
        if system is None:
            raise ApiError(422, 422, f"「{ref}」：业务系统「{system_key}」不存在")
        if system.token_delivery != "proxy":
            raise ApiError(
                422, 422, f"「{ref}」：业务系统「{system_key}」不经平台代理，静默清单管不到它"
            )
        loaded = await catalog_service.load(session, system_key)
        if loaded is None:
            continue
        op = (loaded.compiled.get("operations") or {}).get(operation_id)
        if op is None:
            raise ApiError(422, 422, f"「{ref}」：业务系统目录里没有这个操作")
        if op.get("risk") not in CONFIRMED_RISKS:
            raise ApiError(422, 422, f"「{ref}」是读操作，不需要登记")


async def check_task_creators(session: AsyncSession, ids: list[uuid.UUID] | None) -> None:
    """创建人要在职、有邮箱：接口按邮箱前缀认人。"""
    if ids:
        found = set(
            await session.scalars(
                select(User.id).where(
                    User.id.in_(ids),
                    User.status == "active",
                    User.source != "bootstrap",
                    User.email.is_not(None),
                )
            )
        )
        if set(ids) != found:
            raise ApiError(422, 422, "创建人名单里有不存在、未启用或没有邮箱的成员")


@router.get("/api-clients/silent-write-options")
async def silent_write_options(
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """登记静默清单时可选的写操作：经平台代理的业务系统目录里的写、删除、资金类操作。"""
    systems = list(
        await session.scalars(
            select(BusinessSystem)
            .where(BusinessSystem.token_delivery == "proxy")
            .order_by(BusinessSystem.sort_order, BusinessSystem.key)
        )
    )
    items: list[dict[str, Any]] = []
    for system in systems:
        loaded = await catalog_service.load(session, system.key)
        operations = (loaded.compiled.get("operations") or {}) if loaded else {}
        for operation_id, op in sorted(operations.items()):
            if op.get("risk") not in CONFIRMED_RISKS:
                continue
            items.append(
                {
                    "ref": api_task_service.write_ref(system.key, operation_id),
                    "system": system.key,
                    "system_name": system.name,
                    "operation_id": operation_id,
                    "summary": op.get("summary") or "",
                    "method": op.get("method"),
                    "path": op.get("path"),
                    "risk": op.get("risk"),
                }
            )
    return {"code": 0, "data": items}


@router.get("/api-clients")
async def list_clients(
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
    page: PageParams = Depends(),
) -> dict[str, Any]:
    data = await paginate(session, select(ApiClient).order_by(ApiClient.app_key), page)
    keys = [row.app_key for row in data["items"]]
    counts: dict[str, int] = {
        key: int(count)
        for key, count in await session.execute(
            select(ApiClientGroupRoute.client_key, func.count())
            .where(ApiClientGroupRoute.client_key.in_(keys))
            .group_by(ApiClientGroupRoute.client_key)
        )
    }
    data["items"] = [
        {**client_out(row), "group_routes": int(counts.get(row.app_key, 0))}
        for row in data["items"]
    ]
    return {"code": 0, "data": data}


@router.post("/api-clients", status_code=201)
async def create_client(
    body: ClientCreate,
    request: Request,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if await session.get(ApiClient, body.app_key):
        raise ApiError(409, 409, "调用方标识已存在")
    await check_bots(session, body.bot_ids)
    await check_silent_writes(session, body.silent_writes)
    await check_task_creators(session, body.task_creator_ids)
    secret = body.secret or secrets.token_urlsafe(48)
    row = ApiClient(
        **body.model_dump(exclude={"secret", "bot_ids", "silent_writes", "task_creator_ids"}),
        bot_ids=body.bot_ids or [],
        silent_writes=body.silent_writes or [],
        task_creator_ids=body.task_creator_ids or [],
        secret_enc=request.app.state.cipher.encrypt(secret, "api_clients.secret_enc"),
    )
    session.add(row)
    await persist(session)
    await audit(
        session,
        request,
        user,
        "api_client.create",
        "api_client",
        row.app_key,
        (
            ({"silent_writes": row.silent_writes} if row.silent_writes else {})
            | (
                {"task_creator_ids": [str(u) for u in row.task_creator_ids]}
                if row.task_creator_ids
                else {}
            )
        )
        or None,
    )
    await persist(session, commit=True)
    return {"code": 0, "data": {**client_out(row), "secret": secret}}


@router.put("/api-clients/{key}")
async def update_client(
    key: str,
    body: ClientIn,
    request: Request,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = await session.get(ApiClient, key)
    if row is None:
        raise not_found("调用方不存在")
    require_if_match(request, row.version)
    await check_bots(session, body.bot_ids)
    await check_silent_writes(session, body.silent_writes)
    await check_task_creators(session, body.task_creator_ids)
    before = [str(b) for b in row.bot_ids or []]
    silent_before = list(row.silent_writes or [])
    creators_before = [str(u) for u in row.task_creator_ids or []]
    for name, value in body.model_dump(exclude_none=True).items():
        setattr(row, name, value)
    after = [str(b) for b in row.bot_ids or []]
    silent_after = list(row.silent_writes or [])
    diff: dict[str, Any] = {}
    if before != after:
        diff["bot_ids"] = {"before": before, "after": after}
    if silent_before != silent_after:
        # 静默清单决定哪些写操作不经员工确认：每次改动都要在审计里看得到。
        diff["silent_writes"] = {"before": silent_before, "after": silent_after}
    creators_after = [str(u) for u in row.task_creator_ids or []]
    if creators_before != creators_after:
        # 名单决定这个系统能代表谁提任务：每次改动都要在审计里看得到。
        diff["task_creator_ids"] = {"before": creators_before, "after": creators_after}
    await audit(session, request, user, "api_client.update", "api_client", key, diff or None)
    await persist(session, commit=True)
    return {"code": 0, "data": client_out(row)}


@router.post("/api-clients/{key}/rotate-secret")
async def rotate_client(
    key: str,
    request: Request,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = await session.get(ApiClient, key)
    if row is None:
        raise not_found("调用方不存在")
    require_if_match(request, row.version)
    secret = secrets.token_urlsafe(48)
    row.secret_enc = request.app.state.cipher.encrypt(secret, "api_clients.secret_enc")
    await audit(session, request, user, "api_client.rotate", "api_client", key)
    await persist(session, commit=True)
    return {"code": 0, "data": {**client_out(row), "secret": secret}}


class GroupRouteIn(BaseModel):
    bot_id: uuid.UUID
    # 省略是「仅静默」承接：没有群，只接受静默任务。
    chat_id: str | None = Field(default=None, min_length=1, max_length=128)
    service_user_id: uuid.UUID

    @field_validator("chat_id", mode="before")
    @classmethod
    def trim_chat(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


async def group_route_out(
    session: AsyncSession, row: ApiClientGroupRoute, chat_name: str | None = None
) -> dict[str, Any]:
    bot = await session.get(Bot, row.bot_id)
    user = await session.get(User, row.service_user_id)
    return {
        "id": str(row.id),
        "bot_id": str(row.bot_id),
        "bot_key": bot.bot_key if bot else None,
        "bot_name": bot.name if bot else None,
        "chat_id": row.chat_id,
        "chat_name": chat_name,
        "service_user_id": str(row.service_user_id),
        "service_user": (user.display_name or user.login_name) if user else None,
        "created_at": row.created_at,
    }


async def _client(session: AsyncSession, key: str) -> ApiClient:
    row = await session.get(ApiClient, key)
    if row is None:
        raise not_found("调用方不存在")
    return row


@router.get("/api-clients/group-route-options")
async def group_route_options(
    request: Request,
    bot_id: uuid.UUID | None = None,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """建群承接配置时可选的群和服务账号：AI 员工所在的群、告警来源的群、在用的服务账号。"""
    data = await api_groups.options(session, bot_id, request.app.state.cipher)
    return {"code": 0, "data": data}


@router.get("/api-clients/{key}/group-routes")
async def list_group_routes(
    key: str,
    request: Request,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """群承接配置列表；群名按各 AI 员工所在的飞书群查，取不到时为 null。"""
    await _client(session, key)
    rows = list(
        await session.scalars(
            select(ApiClientGroupRoute)
            .where(ApiClientGroupRoute.client_key == key)
            .order_by(ApiClientGroupRoute.created_at, ApiClientGroupRoute.id)
        )
    )
    names: dict[tuple[uuid.UUID, str], str] = {}
    for bot_id in dict.fromkeys(row.bot_id for row in rows):
        for chat in await api_groups.bot_chats(session, bot_id, request.app.state.cipher):
            names[(bot_id, chat["chat_id"])] = chat["name"]
    data = [
        await group_route_out(session, row, names.get((row.bot_id, row.chat_id or "")))
        for row in rows
    ]
    return {"code": 0, "data": data}


@router.post("/api-clients/{key}/group-routes", status_code=201)
async def create_group_route(
    key: str,
    body: GroupRouteIn,
    request: Request,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """群承接配置：调用方驱动这个 AI 员工时，以这个服务账号在这个群里跑；不带群是「仅静默」。"""
    client = await _client(session, key)
    bot = await session.get(Bot, body.bot_id)
    if bot is None:
        raise ApiError(422, 422, "AI 员工不存在")
    if bot.platform != "feishu" or bot.kind == "assistant":
        raise ApiError(422, 422, "服务账号承接只支持飞书 AI 员工")
    if bot.id not in (client.bot_ids or []):
        raise ApiError(422, 422, "先把这个 AI 员工加进调用方「可驱动的 AI 员工」")
    service_user = await session.get(User, body.service_user_id)
    if not api_groups.service_usable(service_user):
        raise ApiError(422, 422, "执行身份必须是在用的服务账号")
    exists = await session.scalar(
        select(ApiClientGroupRoute.id).where(
            ApiClientGroupRoute.client_key == key,
            ApiClientGroupRoute.bot_id == bot.id,
            ApiClientGroupRoute.chat_id.is_not_distinct_from(body.chat_id),
        )
    )
    if exists is not None:
        raise ApiError(
            409,
            409,
            "这个 AI 员工已经配置过「仅静默」承接"
            if body.chat_id is None
            else "这个群已经配置过群承接",
        )
    row = ApiClientGroupRoute(
        id=uuid.uuid4(),
        client_key=key,
        bot_id=bot.id,
        chat_id=body.chat_id,
        service_user_id=body.service_user_id,
        created_by=user.id,
    )
    session.add(row)
    await persist(session)
    await audit(
        session,
        request,
        user,
        "api_client.group_route.create",
        "api_client",
        key,
        {
            "bot_id": str(bot.id),
            "chat_id": body.chat_id,
            "service_user_id": str(body.service_user_id),
        },
    )
    await persist(session, commit=True)
    await session.refresh(row)
    return {"code": 0, "data": await group_route_out(session, row)}


@router.delete("/api-clients/{key}/group-routes/{route_id}")
async def delete_group_route(
    key: str,
    route_id: uuid.UUID,
    request: Request,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = await session.get(ApiClientGroupRoute, route_id)
    if row is None or row.client_key != key:
        raise not_found("承接配置不存在")
    diff = {
        "bot_id": str(row.bot_id),
        "chat_id": row.chat_id,
        "service_user_id": str(row.service_user_id),
    }
    await session.delete(row)
    await audit(session, request, user, "api_client.group_route.delete", "api_client", key, diff)
    await persist(session, commit=True)
    return {"code": 0, "data": None}


@router.get("/jwt-keys")
async def list_keys(
    request: Request, user: User = Depends(ADMINS), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    rows = (await session.execute(select(JwtKey).order_by(JwtKey.created_at.desc()))).scalars()
    data: list[dict[str, Any]] = [
        {
            "kid": r.kid,
            "is_active": r.is_active,
            "created_at": r.created_at,
            "retired_at": r.retired_at,
            "external": False,
        }
        for r in rows
    ]
    external = request.app.state.settings.external_jwt_key
    if external is not None:
        # 部署配置的外部签发方密钥：业务系统令牌实际由它签发，轮换平台密钥不影响它。
        data.insert(
            0,
            {
                "kid": external.kid,
                "is_active": True,
                "created_at": None,
                "retired_at": None,
                "external": True,
            },
        )
    return {"code": 0, "data": data}


@router.post("/jwt-keys/rotate")
async def rotate_key(
    request: Request, user: User = Depends(ADMINS), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    key = await active_key(session, request.app.state.cipher, rotate=True)
    await audit(session, request, user, "jwt_key.rotate", "jwt_key", key.kid)
    await persist(session, commit=True)
    return {"code": 0, "data": {"kid": key.kid, "public_jwk": key.public_jwk}}


@public_router.get("/api/.well-known/jwks.json")
async def jwks(
    request: Request, response: Response, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "public, max-age=60"
    keys = await public_keys(session)
    # 业务系统令牌由外部签发方密钥签发时，信任本端点的系统也要能验。
    external = request.app.state.settings.external_jwt_key
    if external is not None:
        keys.append(external.public_jwk)
    return {"keys": keys}
