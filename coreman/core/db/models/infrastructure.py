"""系统授权、调用方凭证与 ES256 密钥。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Text,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from coreman.core.db.base import Base, TimestampMixin, enum_check

TOKEN_DELIVERIES = ("env", "proxy", "mcp")
# 线上和仿真环境都操作线上数据，只有测试环境连接测试数据。
SYSTEM_ENVIRONMENTS = ("production", "sand", "test")
# 平台代理的批量与调用上限：列名 → (默认, 最小, 最大)。管理员只能在这个范围内按系统调整。
PROXY_LIMITS: dict[str, tuple[int, int, int]] = {
    "batch_write_max": (1000, 1, 50000),
    "batch_destructive_max": (50, 1, 500),
    "proxy_calls_per_turn": (3000, 1, 20000),
    "batch_interval_ms": (0, 0, 60000),
}


def _limit_checks() -> tuple[CheckConstraint, ...]:
    return tuple(
        CheckConstraint(f"{name} BETWEEN {low} AND {high}", name=name)
        for name, (_default, low, high) in PROXY_LIMITS.items()
    )


class BusinessSystem(TimestampMixin, Base):
    __tablename__ = "systems"
    __table_args__ = (
        CheckConstraint("key ~ '^[a-z][a-z0-9_]{0,49}$'", name="key_format"),
        CheckConstraint(enum_check("token_delivery", TOKEN_DELIVERIES), name="token_delivery"),
        CheckConstraint(enum_check("environment", SYSTEM_ENVIRONMENTS), name="environment"),
        *_limit_checks(),
    )
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    base_url: Mapped[str | None] = mapped_column(Text)
    # 业务系统按接入规范提供的 OpenAPI 描述地址，与 base_url 同源。
    openapi_url: Mapped[str | None] = mapped_column(Text)
    # 已改名为 openapi_url：保留一个版本给滚动升级中的旧进程读，写入时与 openapi_url 同值。
    sitemap_url: Mapped[str | None] = mapped_column(Text)
    # env：令牌按 BOT_TOKEN_<KEY> 下发到运行环境；proxy：由平台代理调用，令牌不进运行环境；
    # mcp：系统本身是一个 MCP 服务（mcp_url），运行时每轮带着发言者令牌挂载它。
    token_delivery: Mapped[str] = mapped_column(Text, server_default=text("'env'"))
    mcp_url: Mapped[str | None] = mapped_column(Text)
    # MCP 系统里浏览器取密票据接口的地址（一般是集群内地址，与公开的 mcp_url 不同）：平台以
    # 本人身份在服务端查看、兑换、作废 agent 在本人浏览器里取到的密钥。只在 mcp 系统上填写。
    browser_secrets_url: Mapped[str | None] = mapped_column(Text)
    # 这些接口要求的服务密钥（请求头 X-Redeem-Key），用平台密钥加密；接口只写不读。
    browser_secrets_key_enc: Mapped[str | None] = mapped_column(Text)
    # 只供浏览器取密和个人助理的受管工具核对安装。不会授权系统或联动安装。
    managed_mcp_skill_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("skills.id", ondelete="SET NULL")
    )
    # 授权给机器人时自动安装的技能，一般是这个系统的用法说明。
    companion_skill_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("skills.id", ondelete="SET NULL")
    )
    token_provider: Mapped[str] = mapped_column(Text, server_default=text("'builtin'"))
    token_audience: Mapped[str | None] = mapped_column(Text)
    access_test_url: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    environment: Mapped[str] = mapped_column(Text, server_default=text("'production'"))
    sort_order: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    default_for_all_bots: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    allowed_bot_ids: Mapped[list[uuid.UUID] | None] = mapped_column(ARRAY(Uuid))
    # 平台代理（token_delivery=proxy）的批量与调用上限，范围见 PROXY_LIMITS。
    batch_write_max: Mapped[int] = mapped_column(Integer, server_default=text("1000"))
    batch_destructive_max: Mapped[int] = mapped_column(Integer, server_default=text("50"))
    proxy_calls_per_turn: Mapped[int] = mapped_column(Integer, server_default=text("3000"))
    # 批量执行时每项发出前等多久（毫秒），用来给业务系统限速。
    batch_interval_ms: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # 平台代理：契约里声明 `approval: system` 的 write 操作由系统自己审批，平台不再发确认卡。
    # 声明来自业务系统，信不信由管理员在这里决定。
    own_approval: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # 平台代理、测试环境：任务里的写操作本来直接执行；登录、权限这类改了会影响所有人的测试系统
    # 打开它，仍然先发确认卡。
    test_write_confirm: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    __mapper_args__ = {"version_id_col": version}


class BotSystemGrant(Base):
    __tablename__ = "bot_system_grants"
    bot_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True
    )
    system_key: Mapped[str] = mapped_column(
        Text, ForeignKey("systems.key", ondelete="CASCADE"), primary_key=True
    )
    # 平台代理调用（token_delivery=proxy）时是否允许 write、destructive、financial 级操作
    # （都要提问人在确认卡上确认）。
    allow_write: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    granted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


ACCESS_REQUEST_STATUSES = ("pending", "approved", "rejected", "withdrawn")


class SystemAccessRequest(Base):
    """所有者确认后、为他的个人助理申请一个白名单外的业务系统；平台管理员批准或拒绝。

    `reason` 与 `decision_note` 是写给对方看的话，明文存。同一助理同一系统同时只有一张 `pending`。
    """

    __tablename__ = "system_access_requests"
    __table_args__ = (
        CheckConstraint(enum_check("status", ACCESS_REQUEST_STATUSES), name="status"),
        Index(
            "system_access_requests_pending_uq",
            "bot_id",
            "system_key",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index("system_access_requests_status_idx", "status", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    gap_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("assistant_gaps.id", ondelete="SET NULL")
    )
    system_key: Mapped[str] = mapped_column(Text, ForeignKey("systems.key", ondelete="CASCADE"))
    write: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    reason: Mapped[str] = mapped_column(Text)
    requested_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    decision_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SystemGrantAudit(Base):
    """已弃用：原先只写不读，现已停止写入，授权变更以 audit_logs 的 bot.system_grants /
    system.update 为准。映射只为让模型与迁移保持一致（alembic check），不从 models 包导出、
    不得再读写；按 expand-only 规则表本身保留，下个版本随迁移一并删除。"""

    __tablename__ = "system_grant_audit"
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    bot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    requested: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    approved: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


CATALOG_STATUSES = ("ok", "stale", "error")


class SystemCatalog(Base):
    """业务系统的操作目录：拉取到的 OpenAPI 描述编译后的结果，按系统一行。

    `compiled` 是编译后的目录（见 core/systems_catalog/compiler.py），不保存描述原文；
    `compiler_version` 落后于当前编译器时，下次复查不带 If-None-Match 重新拉取并编译。
    """

    __tablename__ = "system_catalogs"
    __table_args__ = (CheckConstraint(enum_check("status", CATALOG_STATUSES), name="status"),)
    system_key: Mapped[str] = mapped_column(
        Text, ForeignKey("systems.key", ondelete="CASCADE"), primary_key=True
    )
    spec_url: Mapped[str] = mapped_column(Text)
    etag: Mapped[str | None] = mapped_column(Text)
    spec_sha256: Mapped[str | None] = mapped_column(Text)
    spec_bytes: Mapped[int | None] = mapped_column(Integer)
    # 最近一次拿到新内容、最近一次复查（含 304 与失败）。
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    operation_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    hidden_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    module_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    lint: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    compiled: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    compiler_version: Mapped[int] = mapped_column(Integer, server_default=text("0"))


TOKEN_ISSUE_PURPOSES = ("chat", "cron", "health", "access_test", "catalog", "proxy")


class BusinessTokenIssue(Base):
    """每次为业务系统签发的令牌：只记令牌标识和签发上下文，不记令牌本身。

    业务系统日志里的 token_id（JWT 的 jti）按它查回是哪个 AI 员工、哪一轮任务、替谁签的。
    不加外键：机器人、用户删除后签发记录仍要能追溯。
    """

    __tablename__ = "business_token_issues"
    __table_args__ = (
        CheckConstraint(enum_check("purpose", TOKEN_ISSUE_PURPOSES), name="purpose"),
        Index(
            "business_token_issues_token_idx",
            "token_id",
            postgresql_where=text("token_id IS NOT NULL"),
        ),
        Index("business_token_issues_task_idx", "task_id"),
        Index("business_token_issues_time_idx", "issued_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    purpose: Mapped[str] = mapped_column(Text)
    task_id: Mapped[int | None] = mapped_column(BigInteger)
    bot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    subject: Mapped[str] = mapped_column(Text)
    system_key: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(Text)
    audience: Mapped[str] = mapped_column(Text)
    # JWT 的 jti；外部签发方返回不透明令牌时为空。
    token_id: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 为成员本机 Agent 签发（没有任务）：OAuth 授权 id。
    oauth_grant_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class SystemCall(Base):
    """平台代理的一次业务系统调用（含被策略拒绝的）：只记元数据，不记参数、响应和令牌。

    `token_id` 是代理令牌的 jti，与 business_token_issues 对账；
    不加外键，机器人、用户删除后仍可追溯。
    """

    __tablename__ = "system_calls"
    __table_args__ = (
        Index("system_calls_task_idx", "task_id"),
        Index("system_calls_time_idx", "called_at"),
        Index("system_calls_user_time_idx", "user_id", "called_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    called_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    task_id: Mapped[int | None] = mapped_column(BigInteger)
    bot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    system_key: Mapped[str] = mapped_column(Text)
    operation_id: Mapped[str] = mapped_column(Text)
    method: Mapped[str] = mapped_column(Text)
    risk: Mapped[str] = mapped_column(Text)
    # ok / http_error / denied / invalid / unreachable；staged：个人助理无人在场时提交给所有者审批
    outcome: Mapped[str] = mapped_column(Text)
    status_code: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    token_id: Mapped[str | None] = mapped_column(Text)
    # 响应太大或是文件时转存到短期附件存储（stored_objects.id）；不加外键，附件过期删除后仍留记录。
    object_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # 成员本机 Agent 经目录 MCP 的调用（没有任务）：OAuth 授权 id。
    oauth_grant_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


BATCH_ITEM_STATUSES = (
    "pending",
    "sending",
    "ok",
    "http_error",
    "unreachable",
    "unknown",
    "skipped",
)


class SystemBatchItem(Base):
    """批量写操作里的一项（批次本身是 `interaction_states` 的 `systems_batch`）。

    请求与结果摘要按批次和行号加密；`sending` 是「已经要发出、结果还没写回」，进程中途没了的
    记为 `unknown`，不再重发。
    """

    __tablename__ = "system_batch_items"
    __table_args__ = (
        CheckConstraint(enum_check("status", BATCH_ITEM_STATUSES), name="status"),
        # 取下一个待执行项直接走这里，不随已处理的项数变慢。
        Index(
            "system_batch_items_pending_idx",
            "batch_id",
            "seq",
            postgresql_where=text("status = 'pending'"),
        ),
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("interaction_states.id", ondelete="CASCADE"), primary_key=True
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_enc: Mapped[str] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    # 记为 sending 的时刻：刚发出不久的可能还在途，过了宽限仍没有结果才算结果未知。
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status_code: Mapped[int | None] = mapped_column(Integer)
    brief_enc: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApiClient(TimestampMixin, Base):
    __tablename__ = "api_clients"
    app_key: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    secret_enc: Mapped[str] = mapped_column(Text, comment="enc")
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    # `tasks` 接口组能驱动的 AI 员工；空表示一个都不能。
    bot_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid()), server_default=text("'{}'"))
    # `tasks` 接口组里允许静默执行（不发确认卡）的写操作，`<业务系统标识>.<operationId>`。
    silent_writes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    # `work_tasks` 接口组能以谁的名义建任务（创建人）；空表示一个都不能。
    task_creator_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid()), server_default=text("'{}'")
    )
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    __mapper_args__ = {"version_id_col": version}


class JwtKey(Base):
    __tablename__ = "jwt_keys"
    __table_args__ = (
        Index(
            "jwt_keys_one_active_idx", "is_active", unique=True, postgresql_where=text("is_active")
        ),
    )
    kid: Mapped[str] = mapped_column(Text, primary_key=True)
    private_pem_enc: Mapped[str] = mapped_column(Text, comment="enc")
    public_jwk: Mapped[dict[str, Any]] = mapped_column(JSONB)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
