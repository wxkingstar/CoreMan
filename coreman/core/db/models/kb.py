"""调度员知识库：从白名单来源抽出的事实条目，以及每次抽取与编译的运行记录。

见 docs/superpowers/specs/2026-11-28-dispatcher-knowledge-base.md。条目是脱敏后的事实，不带
原话；Wiki 里每句知识用 `K-<id>` 指回条目，条目再指回来源。
"""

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
    PrimaryKeyConstraint,
    Text,
    Uuid,
)
from sqlalchemy import text as sql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from coreman.core.db.base import Base, enum_check

KNOWLEDGE_KINDS = ("system", "role", "bot", "decision", "process", "term")
KNOWLEDGE_CONFIDENCES = ("stated", "inferred")
KNOWLEDGE_SOURCES = ("task", "rules", "catalog", "roster", "group", "cron", "usage")
KNOWLEDGE_ITEM_STATUSES = ("pending", "compiled", "dropped", "purged")
KNOWLEDGE_RUN_MODES = ("daily", "cold_start", "purge")
KNOWLEDGE_RUN_STATUSES = ("running", "ok", "skipped", "needs_review", "failed")
# 一个群没被扫描的自动原因：外部群、群名敏感、查不到群信息（按外部群处理）、其实只有一个人。
KNOWLEDGE_CHAT_SKIPS = ("external", "sensitive_name", "unknown", "solo")


class KnowledgeItem(Base):
    __tablename__ = "knowledge_items"
    __table_args__ = (
        CheckConstraint(enum_check("kind", KNOWLEDGE_KINDS), name="kind"),
        CheckConstraint(enum_check("confidence", KNOWLEDGE_CONFIDENCES), name="confidence"),
        CheckConstraint(enum_check("source_kind", KNOWLEDGE_SOURCES), name="source_kind"),
        CheckConstraint(enum_check("status", KNOWLEDGE_ITEM_STATUSES), name="status"),
        Index("knowledge_items_bot_status_idx", "bot_id", "status", "id"),
        Index("knowledge_items_source_idx", "source_kind", "source_ref"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(Text)
    topic: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    occurred_on: Mapped[date | None] = mapped_column(Date)
    confidence: Mapped[str] = mapped_column(Text, server_default=sql("'stated'"))
    source_kind: Mapped[str] = mapped_column(Text)
    # 任务编号、员工标识加文件路径、系统标识；写进 Wiki 的来源标记由它和 `K-<id>` 拼出。
    source_ref: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=sql("'pending'"))
    # 规则过滤命中的规则名，或 `not_compiled`（几次编译都没有落到任何一页）。
    dropped_reason: Mapped[str | None] = mapped_column(Text)
    # 交给编译回合的次数：超过上限仍没落页的不再重试。
    attempts: Mapped[int] = mapped_column(Integer, server_default=sql("0"))
    run_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("knowledge_runs.id", ondelete="SET NULL")
    )
    compiled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )


class KnowledgeRun(Base):
    __tablename__ = "knowledge_runs"
    __table_args__ = (
        CheckConstraint(enum_check("mode", KNOWLEDGE_RUN_MODES), name="mode"),
        CheckConstraint(enum_check("status", KNOWLEDGE_RUN_STATUSES), name="status"),
        Index("knowledge_runs_started_idx", "started_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    mode: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=sql("'running'"))
    # 实际用的后端与模型；没选出后端（跳过）时为空。
    provider: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    batches: Mapped[int] = mapped_column(Integer, server_default=sql("0"))
    failed_batches: Mapped[int] = mapped_column(Integer, server_default=sql("0"))
    extracted: Mapped[int] = mapped_column(Integer, server_default=sql("0"))
    dropped: Mapped[int] = mapped_column(Integer, server_default=sql("0"))
    compiled: Mapped[int] = mapped_column(Integer, server_default=sql("0"))
    # 各来源的批次数、丢弃原因分布、编译后检查的命中等，给管理员看。
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=sql("'{}'::jsonb"))
    # 编译回合自己写的变更摘要。
    summary: Mapped[str] = mapped_column(Text, server_default=sql("''"))
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )
    # 运行中每分钟更新一次：进程被杀后它不再前进，下一次运行据此认出这一行已经死了。
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class KnowledgeChat(Base):
    """知识库见过的群：扫不扫、为什么不扫。

    `manual` 是管理员加的黑名单；`skip_reason` 是平台自己判断的（每 24 小时重查一次）。两者有一个
    成立就不读这个群的对话。
    """

    __tablename__ = "knowledge_chats"
    __table_args__ = (
        PrimaryKeyConstraint("platform", "chat_id"),
        CheckConstraint(
            f"skip_reason IS NULL OR {enum_check('skip_reason', KNOWLEDGE_CHAT_SKIPS)}",
            name="skip_reason",
        ),
    )
    platform: Mapped[str] = mapped_column(Text)
    chat_id: Mapped[str] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    manual: Mapped[bool] = mapped_column(Boolean, server_default=sql("false"))
    skip_reason: Mapped[str | None] = mapped_column(Text)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 移出黑名单的那一天：只读这一天之后的对话，中间的不补。
    scan_from: Mapped[date | None] = mapped_column(Date)
    # 黑名单是谁、什么时候加的。
    excluded_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    excluded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )
