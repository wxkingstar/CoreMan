"""运行时总线表。所有进程只经这些表 + pg_notify 通信。"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    SmallInteger,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from coreman.core.db.base import Base, enum_check

CONNECTION_STATES = ("disconnected", "connecting", "subscribed", "kicked", "auth_failed")
INBOUND_KINDS = ("message", "card_action", "enter_chat", "feedback", "bot_added")
TASK_KINDS = (
    "chat",
    "command",
    "card_action",
    "choice_submit",
    "credential_resume",
    "credential_deliver",
    "approval_resume",
    "cron_run",
    "relay_switch",
    "escalation_media",
    "skill_install",
    "group_observe",
    "assistant_approval_execute",
    "assistant_approval_result",
    "assistant_handover",
    "assistant_job_result",
    "assistant_compile",
    "assistant_subtask",
    "assistant_bot_help",
    "assistant_cold_start",
    "systems_batch_run",
    "background_watch",
    "background_control",
    "background_handback",
)
TASK_LANES = ("normal", "fast")
TASK_STATUSES = ("queued", "claimed", "running", "succeeded", "failed", "cancelled", "timed_out")
DELIVERY_MODES = ("stream", "proactive")
OUTBOX_KINDS = ("send", "card_update", "welcome", "stream_finish", "notify")
OUTBOX_STATUSES = ("pending", "sending", "sent", "failed", "skipped")


def _ts(**kw: Any) -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), **kw)


class ProcessInstance(Base):
    """网关/工作进程的活体登记；id 形如 `<service>-<node>:<host>:<pid>:<boot>`。"""

    __tablename__ = "process_instances"
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    service: Mapped[str] = mapped_column(Text)
    version: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime] = _ts()
    heartbeat_at: Mapped[datetime] = _ts()
    capacity: Mapped[int | None] = mapped_column(Integer)
    running: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    drain_requested_at: Mapped[datetime | None] = _ts()
    stopped_at: Mapped[datetime | None] = _ts()


class BotLease(Base):
    """一个 bot 同时只能被一个网关实例持有；generation 每次续租/抢占单调递增。"""

    __tablename__ = "bot_leases"
    __table_args__ = (
        CheckConstraint(enum_check("connection_state", CONNECTION_STATES), name="connection_state"),
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True
    )
    platform: Mapped[str] = mapped_column(Text)
    holder_instance: Mapped[str | None] = mapped_column(
        Text, ForeignKey("process_instances.id", ondelete="SET NULL")
    )
    generation: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    acquired_at: Mapped[datetime | None] = _ts()
    heartbeat_at: Mapped[datetime | None] = _ts()
    drain_requested_by: Mapped[str | None] = mapped_column(Text)
    drain_requested_at: Mapped[datetime | None] = _ts()
    # 持有者要停机、请别的网关先连上再接手：有它时心跳没过期也能被别的实例认领。
    handoff_requested_at: Mapped[datetime | None] = _ts()
    released_at: Mapped[datetime | None] = _ts()
    connection_state: Mapped[str] = mapped_column(Text, server_default=text("'disconnected'"))

    @property
    def key(self) -> uuid.UUID:
        """租约扫描器用的通用键（见 gateway_common.lease_loop）。"""
        return self.bot_id


class AppLease(Base):
    """个人助理应用的连接租约：一个应用一条长连接，同时只被一个飞书网关实例持有。"""

    __tablename__ = "app_leases"
    __table_args__ = (
        CheckConstraint(enum_check("connection_state", CONNECTION_STATES), name="connection_state"),
    )
    app_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("platform_apps.id", ondelete="CASCADE"), primary_key=True
    )
    holder_instance: Mapped[str | None] = mapped_column(
        Text, ForeignKey("process_instances.id", ondelete="SET NULL")
    )
    generation: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    acquired_at: Mapped[datetime | None] = _ts()
    heartbeat_at: Mapped[datetime | None] = _ts()
    drain_requested_by: Mapped[str | None] = mapped_column(Text)
    drain_requested_at: Mapped[datetime | None] = _ts()
    # 持有者要停机、请别的网关先连上再接手：有它时心跳没过期也能被别的实例认领。
    handoff_requested_at: Mapped[datetime | None] = _ts()
    released_at: Mapped[datetime | None] = _ts()
    connection_state: Mapped[str] = mapped_column(Text, server_default=text("'disconnected'"))

    @property
    def key(self) -> uuid.UUID:
        return self.app_id


class InboundEvent(Base):
    """平台回调落库后的唯一事实；(bot_id, platform_msg_id) 唯一做平台重投去重。"""

    __tablename__ = "inbound_events"
    __table_args__ = (
        CheckConstraint(enum_check("chat_type", ("single", "group")), name="chat_type"),
        CheckConstraint(enum_check("kind", INBOUND_KINDS), name="kind"),
        UniqueConstraint("bot_id", "platform_msg_id", name="uq_inbound_events_bot_id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    platform: Mapped[str] = mapped_column(Text)
    platform_msg_id: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    chat_type: Mapped[str] = mapped_column(Text)
    chat_id: Mapped[str] = mapped_column(Text)
    sender_platform_user_id: Mapped[str | None] = mapped_column(Text)
    sender_open_id: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    reply_context: Mapped[dict[str, Any]] = mapped_column(JSONB)
    received_at: Mapped[datetime] = _ts(server_default=text("now()"))


class Task(Base):
    """工作队列；worker 用 tasks_claim_idx + SKIP LOCKED 抢单。"""

    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(enum_check("lane", TASK_LANES), name="lane"),
        CheckConstraint(enum_check("status", TASK_STATUSES), name="status"),
        Index(
            "tasks_claim_idx",
            "lane",
            text("priority DESC"),
            "id",
            postgresql_where=text("status = 'queued'"),
        ),
        Index(
            "tasks_active_session_idx",
            "bot_id",
            "session_key",
            postgresql_where=text("status IN ('claimed','running')"),
        ),
        Index(
            "tasks_finished_idx", "finished_at", postgresql_where=text("finished_at IS NOT NULL")
        ),
        Index("tasks_heartbeat_idx", "heartbeat_at", postgresql_where=text("status = 'running'")),
        # 删入站事件时外键检查按 inbound_event_id 反查任务；没有它每删一行扫一遍 tasks。
        Index(
            "tasks_inbound_event_idx",
            "inbound_event_id",
            postgresql_where=text("inbound_event_id IS NOT NULL"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(Text)
    lane: Mapped[str] = mapped_column(Text, server_default=text("'normal'"))
    priority: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    session_key: Mapped[str | None] = mapped_column(Text)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    inbound_event_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("inbound_events.id")
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text, server_default=text("'queued'"))
    run_after: Mapped[datetime] = _ts(server_default=text("now()"))
    claimed_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("process_instances.id", ondelete="SET NULL")
    )
    claimed_at: Mapped[datetime | None] = _ts()
    started_at: Mapped[datetime | None] = _ts()
    finished_at: Mapped[datetime | None] = _ts()
    heartbeat_at: Mapped[datetime | None] = _ts()
    cancel_requested_at: Mapped[datetime | None] = _ts()
    cancel_reason: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    dedupe_key: Mapped[str | None] = mapped_column(Text, unique=True)


class TaskStream(Base):
    """一次流式回复的可恢复状态；随 task 级联删除。"""

    __tablename__ = "task_streams"
    __table_args__ = (
        CheckConstraint(enum_check("delivery_mode", DELIVERY_MODES), name="delivery_mode"),
        Index(
            "task_streams_active_idx",
            "bot_id",
            postgresql_where=text("is_complete = false OR finish_pushed_at IS NULL"),
        ),
    )
    task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    platform: Mapped[str] = mapped_column(Text)
    stream_id: Mapped[str] = mapped_column(Text)
    reply_context: Mapped[dict[str, Any]] = mapped_column(JSONB)
    lease_generation: Mapped[int] = mapped_column(BigInteger)
    delivery_mode: Mapped[str] = mapped_column(Text, server_default=text("'stream'"))
    thinking_md: Mapped[str] = mapped_column(Text, server_default=text("''"))
    pending_text: Mapped[str] = mapped_column(Text, server_default=text("''"))
    final_text: Mapped[str | None] = mapped_column(Text)
    pending_card: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    session_url: Mapped[str | None] = mapped_column(Text)
    segment_boundaries: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), server_default=text("'{}'")
    )
    # agent 自己的任务清单：[{"text", "status"}]，status 为 pending / in_progress / completed。
    plan: Mapped[list[dict[str, str]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    # 卡片状态行的数据：最后动作 {at, label}、已知长等待 {until, expect}、疑似卡住 stuck、
    # 中断原因 interrupted（见 core/chat/liveness.py）。
    activity: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    running_since: Mapped[datetime] = _ts()
    is_complete: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    completed_at: Mapped[datetime | None] = _ts()
    version: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    pushed_version: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    finish_pushed_at: Mapped[datetime | None] = _ts()
    background_state: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    updated_at: Mapped[datetime] = _ts(server_default=text("now()"))


class OutboxItem(Base):
    """出站消息队列；dedupe_key 唯一保证「至少一次投递 + 平台侧幂等」。"""

    __tablename__ = "outbox"
    __table_args__ = (
        CheckConstraint(enum_check("kind", OUTBOX_KINDS), name="kind"),
        CheckConstraint(enum_check("status", OUTBOX_STATUSES), name="status"),
        CheckConstraint(
            "(kind = 'notify' AND bot_id IS NULL) OR (kind != 'notify' AND bot_id IS NOT NULL)",
            name="target_kind",
        ),
        Index(
            "outbox_pending_idx",
            "bot_id",
            "not_before",
            "id",
            postgresql_where=text("status = 'pending'"),
        ),
        # 认领语句的外层与同组 NOT EXISTS、scheduler 回收 sending：只看还没落定的这一小撮行。
        Index(
            "outbox_active_idx",
            "bot_id",
            "id",
            postgresql_where=text("status IN ('pending','sending')"),
        ),
        # 失败排查、告警计数、失败 / 跳过条目的保留期清理。
        Index(
            "outbox_failed_idx",
            "bot_id",
            "id",
            postgresql_where=text("status IN ('failed','skipped')"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    bot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="CASCADE")
    )
    platform: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    dedupe_key: Mapped[str] = mapped_column(Text, unique=True)
    target: Mapped[dict[str, Any]] = mapped_column(JSONB)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    lease_generation: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    not_before: Mapped[datetime] = _ts(server_default=text("now()"))
    last_error: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = _ts()
    created_at: Mapped[datetime] = _ts(server_default=text("now()"))


class ChatSession(Base):
    """(bot, 会话键) → relay 会话；session_key 单聊是 user_id、群聊是 chat_id，飞书群话题是
    `<chat_id>#topic:<thread_id>`（见 core/chat/topics.py）。"""

    __tablename__ = "chat_sessions"
    bot_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True
    )
    session_key: Mapped[str] = mapped_column(Text, primary_key=True)
    relay_session_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    backend: Mapped[str] = mapped_column(Text)
    last_speaker_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    last_active_at: Mapped[datetime] = _ts(server_default=text("now()"))
    # 换运行时没能带走原会话时，记下原 relay 会话；新会话首轮带上它最近的对话，随后清空。
    inherited_from: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # 这个会话键从上次换新以来用过的 relay 会话（旧 → 新，{"id", "backend"}）：换运行时带不走
    # 原生会话时，续接文本按它取全，来回切换不丢最初那一段。
    lineage: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    # 话题选了继承群主会话：首轮从这个 relay 会话分叉，成功后清空。
    forked_from: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # 个人助理的主会话每天换新：这个 relay 会话是所有者时区里哪一天开始的。别的会话不写。
    local_day: Mapped[date | None] = mapped_column(Date)
    # 引用回复已带进这个 relay 会话的 API 任务：{"relay_session_id", "ids"}；会话换新即作废。
    api_tasks_loaded: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 额度用完时的自动切换换了模型（换了底座，或目标实例不提供原来的模型）：这个会话下一条
    # 成功的回复末尾告诉使用者换成了哪个模型（值是模型名），说过一次即清空；会话换新也作废。
    switch_notice: Mapped[str | None] = mapped_column(Text)
    # 最近一轮由节点确认会做状态镜像的 relay 会话（见 core/runtime_nodes/state_mirror.py）。
    # 为空或与 relay_session_id 不同，都表示「不确定有镜像」；会话换新后自然对不上，不用另外清。
    mirrored_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # 只改绑定的切换（见 core/bots/rebind.py）之后，这个 relay 会话的原生记录还在上一个实例上：
    # {"session": relay 会话, "relay": 上一个实例, "dir": 那个实例上的工作目录}。这个会话在新实例
    # 上的第一轮开轮前把它接过来（或退回文字续接）并清空；"session" 与 relay_session_id 对不上
    # 的就是过期的，不算数。
    rebound_from: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 换到另一种底座之后、首轮开轮之前为这个会话写的接续摘要（见 core/chat/handoff.py），以及
    # 它是为哪个 relay 会话写的（被留在身后的那个，即沿革最后一项）。首轮用它代替对话原文，
    # 首轮成功即清空。只有 `handoff_summary_for`、没有正文：试过、没写成，这一次续接不再试。
    # 与沿革最后一项对不上的就是为更早一次切换写的，不算数（见 sessions.handoff_of）。
    handoff_summary: Mapped[str | None] = mapped_column(Text)
    handoff_summary_for: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class UserReached(Base):
    """主动推送（cron/webhook）的前置条件：这个用户跟这个 bot 说过话。"""

    __tablename__ = "user_reached"
    bot_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    platform_chat_id: Mapped[str] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = _ts(server_default=text("now()"))
