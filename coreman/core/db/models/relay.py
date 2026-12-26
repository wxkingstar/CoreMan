"""运行时实例与模型目录。"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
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
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from coreman.core.db.base import Base, TimestampMixin, enum_check

RUNTIME_ENVS = ("host", "chroot", "nspawn")
HEALTH_STATUSES = ("healthy", "down", "auth_fail", "timeout", "unknown")
# 自定义外部模型供应商支持的协议（见 core/relay/custom_providers.py）。
PROVIDER_PROTOCOLS = ("anthropic", "openai_responses", "openai_chat")


class RelayServer(TimestampMixin, Base):
    """运行时实例：每个运行时节点注册时按 AI 类型各建一行，请求一律经该节点的反向通道。"""

    __tablename__ = "relay_servers"
    __table_args__ = (
        CheckConstraint("runtime_env IN ('host','chroot','nspawn')", name="runtime_env"),
        CheckConstraint(
            "supported_models_mode IN ('inherit','restricted')", name="supported_models_mode"
        ),
        CheckConstraint("visibility IN ('all','admins','private')", name="visibility"),
        CheckConstraint(
            "health_status IN ('healthy','down','auth_fail','timeout','unknown')",
            name="health_status",
        ),
        # 唯一约束在这里给全名（不再在列上写 unique=True），保证 alembic check 只看到一个同名约束。
        UniqueConstraint("name", name="uq_relay_servers_name"),
    )
    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    runtime_node_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("runtime_nodes.id"), index=True
    )
    name: Mapped[str] = mapped_column(Text)
    model_provider: Mapped[str] = mapped_column(Text)
    supported_models_mode: Mapped[str] = mapped_column(Text, server_default=text("'inherit'"))
    supported_models: Mapped[list[str] | None] = mapped_column(ARRAY(Text()))
    team_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("teams.id"))
    visibility: Mapped[str] = mapped_column(Text, server_default=text("'all'"))
    # 与节点的 owner_id 同步；visibility='private' 时只有他能选这个实例。
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    description: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    # 个人助理池：开通时在池里挑助理最少的在线节点（见 core/assistants/runtime.py）。
    assistant_pool: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # 是否向该实例暴露节点本地订阅模型。关掉后只暴露显式绑定的外部模型。
    allow_subscription_models: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    # 节点按 AI 类型派生的上报令牌（密文），用于 /api/infra/relay/* 与记忆上报的 Bearer 校验。
    agent_token_enc: Mapped[str | None] = mapped_column(Text, comment="enc")
    rate_limit_5h_used_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    rate_limit_5h_resets_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rate_limit_7d_used_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    rate_limit_7d_resets_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rate_limit_probed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quota_observation: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 节点上没在用的席位最后一次采集到的额度：{席位 id: {上面五列}}。当前席位的额度在上面五列。
    seat_quotas: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 管理员暂停服务的席位 id：当前席位暂停时这个实例不再接新员工，上面的员工经自动切换换走。
    paused_seats: Mapped[list[str] | None] = mapped_column(ARRAY(Text()))
    health_status: Mapped[str] = mapped_column(Text, server_default=text("'unknown'"))
    health_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    health_detail: Mapped[str | None] = mapped_column(Text)
    health_latency_ms: Mapped[int | None] = mapped_column(Integer)
    health_fail_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    driver_health: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    model_health: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    last_model_failure: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    relay_version: Mapped[str | None] = mapped_column(Text)
    relay_mode: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    # 已废弃，下个版本删除：独立中继实例的专用列。代码不再读写，仅为滚动升级窗口内
    # 旧版本进程仍会 SELECT 它们而保留（迁移 0022 已放宽为可空）。
    host: Mapped[str | None] = mapped_column(Text)
    clawrelay_port: Mapped[int | None] = mapped_column(Integer)
    agent_port: Mapped[int | None] = mapped_column(Integer)
    ssh_user: Mapped[str | None] = mapped_column(Text)
    runtime_env: Mapped[str | None] = mapped_column(Text, server_default=text("'host'"))
    chroot_path: Mapped[str | None] = mapped_column(Text)
    runtime_user: Mapped[str | None] = mapped_column(Text)
    # 乐观锁，语义同 PlatformApp.version。
    __mapper_args__ = {"version_id_col": version}

    @property
    def relay_url(self) -> str:
        """实例标识（展示与会话链接用），不参与请求路由；未绑定节点时为空串。"""
        if self.runtime_node_id is None:
            return ""
        return f"runtime://{self.runtime_node_id}/{self.model_provider}"


class ModelCatalog(TimestampMixin, Base):
    """provider 下的可用模型；替代代码常量 MODEL_PROVIDERS / RETIRED_MODELS。"""

    __tablename__ = "model_catalog"
    __table_args__ = (
        PrimaryKeyConstraint("provider", "model"),
        CheckConstraint("work_tier IN ('fast','standard','deep')", name="work_tier"),
    )
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str | None] = mapped_column(Text)
    is_default: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    retired: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    supports_xhigh: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    supports_max: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    sort_order: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # 调度员派活时选的档位用这个模型（见 core/work_tasks/tiers.py）；空 = 不参与。
    work_tier: Mapped[str | None] = mapped_column(Text)


class ModelProvider(TimestampMixin, Base):
    """平台集中配置的外部模型供应商（地址、密钥与可登记模型）。"""

    __tablename__ = "model_providers"
    __table_args__ = (UniqueConstraint("slug", name="uq_model_providers_slug"),)
    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    slug: Mapped[str] = mapped_column(Text)
    display_name: Mapped[str] = mapped_column(Text)
    endpoints: Mapped[dict[str, str]] = mapped_column(JSONB)
    api_key_enc: Mapped[str] = mapped_column(Text)
    extra_headers_enc: Mapped[str | None] = mapped_column(Text)
    models: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    __mapper_args__ = {"version_id_col": version}


class RelayProviderBinding(TimestampMixin, Base):
    """运行时实例与外部模型供应商的绑定；心跳不写这张表。"""

    __tablename__ = "relay_provider_bindings"
    __table_args__ = (
        CheckConstraint(enum_check("protocol", PROVIDER_PROTOCOLS), name="protocol"),
        UniqueConstraint(
            "relay_server_id",
            "provider_id",
            name="uq_relay_provider_bindings_relay_provider",
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    relay_server_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("relay_servers.id", ondelete="CASCADE"), index=True
    )
    provider_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("model_providers.id"), index=True
    )
    protocol: Mapped[str] = mapped_column(Text)
    allowed_models: Mapped[list[str]] = mapped_column(ARRAY(Text))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    provider: Mapped[ModelProvider] = relationship(ModelProvider, lazy="raise")


class RuntimeAccount(Base):
    """运行时账号的额度。额度属于席位登录的账号，不属于实例或席位：同一个账号在别的节点、
    在备用席位上都是这一行。实例上的 rate_limit_* / quota_observation 是当前席位账号的投影。

    `account` 是小写邮箱；OpenCode 没有邮箱，按席位区分（`服务商名#节点 id:席位 id`，见
    core/relay/accounts.py 的 seat_ref）。两个窗口的数值与实例列同一口径；
    `observation` 与 `relay_servers.quota_observation` 同结构，`probed_at` 对应
    `rate_limit_probed_at`。`exhausted_until` 是已知用完时预计恢复的时间，过了就不算用完。
    """

    __tablename__ = "runtime_accounts"
    __table_args__ = (PrimaryKeyConstraint("provider", "account"),)
    provider: Mapped[str] = mapped_column(Text)
    account: Mapped[str] = mapped_column(Text)
    plan_type: Mapped[str | None] = mapped_column(Text)
    five_hour_used_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    five_hour_resets_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    five_hour_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    seven_day_used_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    seven_day_resets_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    seven_day_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    probed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observation: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    exhausted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_limit_hit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class RuntimeAccountReading(Base):
    """运行时账号额度的历史读数。账号行只留最新一次，这里把每次变化按时间留下来（写入规则见
    core/relay/accounts.py 的 record_reading），重新分配运行时用它估一个 5 小时窗口相当于
    7 天额度的多少。四个数值与账号行同名的列同一口径；过了保留期由调度器清理。"""

    __tablename__ = "runtime_account_readings"
    __table_args__ = (
        Index("runtime_account_readings_account_idx", "provider", "account", "observed_at"),
        Index("runtime_account_readings_observed_idx", "observed_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    provider: Mapped[str] = mapped_column(Text)
    account: Mapped[str] = mapped_column(Text)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    five_hour_used_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    five_hour_resets_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    seven_day_used_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    seven_day_resets_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RuntimeNodeLink(Base):
    """两台节点上同一位员工的工作目录是不是同一份（共享盘）。换运行时探测过一次就记一行，
    自动切换据此判断换过去要不要搬文件；没有记录的一对按不共享算。`node_a` 是两个 id 里
    字符串较小的那个，一对节点只有一行。"""

    __tablename__ = "runtime_node_links"
    __table_args__ = (PrimaryKeyConstraint("node_a", "node_b"),)
    node_a: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("runtime_nodes.id", ondelete="CASCADE")
    )
    node_b: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("runtime_nodes.id", ondelete="CASCADE")
    )
    shared: Mapped[bool] = mapped_column(Boolean)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


AUTO_SWITCH_TRIGGERS = (
    "pre_turn",
    "limit_hit",
    "manual_evacuate",
    "dispatcher_request",
    "seat_paused",
    "node_offline",
)
AUTO_SWITCH_OUTCOMES = ("observed", "switched", "waiting", "failed", "skipped")


class AutoSwitchEvent(Base):
    """自动切换的一次决定：什么时候、哪位员工、因为什么、从哪换到哪、结果如何。

    `mode` 是当时全平台的档位（observe 只记不动手）。`from_account` / `target_account` 是给人看
    的账号（OpenCode 是服务商名），不是 runtime_accounts 的键。`detail.plan` 是当时排好的候选
    （截断）。`resume_at` 只在 outcome=waiting 时有：预计额度恢复、自动继续的时间。
    """

    __tablename__ = "auto_switch_events"
    __table_args__ = (
        CheckConstraint(
            "trigger IN ('pre_turn','limit_hit','manual_evacuate','dispatcher_request',"
            "'seat_paused','node_offline')",
            name="trigger",
        ),
        CheckConstraint("mode IN ('observe','on')", name="mode"),
        CheckConstraint(
            "outcome IN ('observed','switched','waiting','failed','skipped')", name="outcome"
        ),
        CheckConstraint("kind IS NULL OR kind IN ('seat','relay')", name="kind"),
        Index("auto_switch_events_bot_idx", "bot_id", "id"),
        Index("auto_switch_events_created_idx", "created_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    trigger: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(Text)
    from_relay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    from_seat_id: Mapped[str | None] = mapped_column(Text)
    from_account: Mapped[str | None] = mapped_column(Text)
    # 选中的候选；没有可选的为空。
    tier: Mapped[int | None] = mapped_column(SmallInteger)
    kind: Mapped[str | None] = mapped_column(Text)
    target_relay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    target_seat_id: Mapped[str | None] = mapped_column(Text)
    target_account: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(Text)
    lossy: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    error: Mapped[str | None] = mapped_column(Text)
    resume_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
