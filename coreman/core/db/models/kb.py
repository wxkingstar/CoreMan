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
    UniqueConstraint,
    Uuid,
)
from sqlalchemy import text as sql
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from coreman.core.db.base import Base, enum_check

KNOWLEDGE_KINDS = ("system", "role", "bot", "decision", "process", "term")
KNOWLEDGE_CONFIDENCES = ("stated", "inferred")
KNOWLEDGE_SOURCES = ("task", "rules", "catalog", "roster", "group", "cron", "usage")
KNOWLEDGE_ITEM_STATUSES = ("pending", "compiled", "dropped", "purged", "retracted")
KNOWLEDGE_RUN_MODES = ("daily", "cold_start", "purge")
KNOWLEDGE_RUN_STATUSES = ("running", "ok", "skipped", "needs_review", "failed")
# 一个群没被扫描的自动原因：外部群、群名敏感、查不到群信息（按外部群处理）、其实只有一个人。
KNOWLEDGE_CHAT_SKIPS = ("external", "sensitive_name", "unknown", "solo")

KNOWLEDGE_TOPICS = ("company", "systems", "roles", "bots", "decisions", "playbooks", "other")
KNOWLEDGE_VISIBILITIES = ("visible", "held", "hidden", "released")
KNOWLEDGE_STATEMENT_STATUSES = ("current", "unconfirmed", "superseded", "withdrawn")
KNOWLEDGE_ORIGINS = ("compiled", "human")
KNOWLEDGE_PLACED = ("done", "skipped", "failed")
# live 是大家看到、查到的；shadow 是平台自己编的那一份，和 live 并行对照；archive 是切换前的 live。
KNOWLEDGE_EDITIONS = ("live", "shadow", "archive")
KNOWLEDGE_FEEDBACK_STATUSES = ("open", "resolved", "dismissed")


class KnowledgeItem(Base):
    __tablename__ = "knowledge_items"
    __table_args__ = (
        CheckConstraint(enum_check("kind", KNOWLEDGE_KINDS), name="kind"),
        CheckConstraint(enum_check("confidence", KNOWLEDGE_CONFIDENCES), name="confidence"),
        CheckConstraint(enum_check("source_kind", KNOWLEDGE_SOURCES), name="source_kind"),
        CheckConstraint(enum_check("status", KNOWLEDGE_ITEM_STATUSES), name="status"),
        CheckConstraint(
            f"placed IS NULL OR {enum_check('placed', KNOWLEDGE_PLACED)}", name="placed"
        ),
        Index("knowledge_items_bot_status_idx", "bot_id", "status", "id"),
        Index("knowledge_items_source_idx", "source_kind", "source_ref"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # 承接员工删掉之后条目留着：它们是全公司的，不属于这个员工。
    bot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="SET NULL")
    )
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
    # 出自规则文档的哪几段，写成 `<文件>#<段的哈希>`；段都没了，这条就失效（retracted）。
    source_parts: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=sql("'{}'"))
    # 平台自己编译（见 core/kb/changes.py）时的去处，和写进工作目录的那一套分开记；空是还没处理。
    placed: Mapped[str | None] = mapped_column(Text)
    place_attempts: Mapped[int] = mapped_column(Integer, server_default=sql("0"))
    # 正本还在工作目录时，影子版一侧发现原文没了：只影响影子版，换正本时才并进 `status`。
    lapsed: Mapped[bool] = mapped_column(Boolean, server_default=sql("false"))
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
    bot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="SET NULL")
    )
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


class KnowledgePage(Base):
    """知识库的一页，同一路径在每个版本（`edition`）里各有一份。

    正本在承接员工的工作目录里时，live 由每次运行后同步过来（见 core/kb/pages.py）；切到平台以后
    live 就是正本（见 core/kb/editions.py）。`visibility` 只存在这里，不被同步覆盖：held 是标题或
    小节名带敏感词、等管理员看，hidden 和 released 是管理员定的。
    """

    __tablename__ = "knowledge_pages"
    __table_args__ = (
        UniqueConstraint("edition", "path"),
        CheckConstraint(enum_check("edition", KNOWLEDGE_EDITIONS), name="edition"),
        CheckConstraint(enum_check("topic", KNOWLEDGE_TOPICS), name="topic"),
        CheckConstraint(enum_check("visibility", KNOWLEDGE_VISIBILITIES), name="visibility"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    edition: Mapped[str] = mapped_column(Text, server_default=sql("'live'"))
    # `docs/` 下的路径，不带扩展名，如 `systems/orders`。
    path: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text, server_default=sql("''"))
    topic: Mapped[str] = mapped_column(Text)
    visibility: Mapped[str] = mapped_column(Text, server_default=sql("'visible'"))
    # 标题和小节名里的敏感词；管理员放开后留着当时的词，之后多出新的词要重新看。
    held_for: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=sql("'{}'"))
    # 只在正文里提到的敏感词：不隐藏，给管理员筛选用。
    mentions: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=sql("'{}'"))
    # 平台每改一次加一；写入时核对，免得盖掉别人刚改的。
    version: Mapped[int] = mapped_column(Integer, server_default=sql("1"))
    # 并进了哪一页（路径）；这样的页没有句子，只用来让旧路径还能找到新页。
    merged_into: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )
    # 内容最近一次变化的时间；同步时没有变化不动它。
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )


class KnowledgeStatement(Base):
    """一页里的一句：一行列表、一段话或一张表格，Markdown 原样保存，句末带来源标记。"""

    __tablename__ = "knowledge_statements"
    __table_args__ = (
        CheckConstraint(enum_check("status", KNOWLEDGE_STATEMENT_STATUSES), name="status"),
        CheckConstraint(enum_check("origin", KNOWLEDGE_ORIGINS), name="origin"),
        Index(
            "knowledge_statements_superseded_by_idx",
            "superseded_by",
            postgresql_where=sql("superseded_by IS NOT NULL"),
        ),
        Index(
            "knowledge_statements_disputes_idx",
            "disputes",
            postgresql_where=sql("disputes IS NOT NULL"),
        ),
        Index("knowledge_statements_page_idx", "page_id", "position"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    page_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("knowledge_pages.id", ondelete="CASCADE")
    )
    # 所在小节的标题行，带 `#`；一页开头还没有小节时为空。三级标题下带上它的二级标题，用换行隔开。
    section: Mapped[str] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    # human 是人写的或确认过的，编译不能改它，只能另记一条不同的说法。
    origin: Mapped[str] = mapped_column(Text, server_default=sql("'compiled'"))
    superseded_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("knowledge_statements.id", ondelete="SET NULL")
    )
    # 和哪一句说法不同；依据不如它，所以待确认。
    disputes: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("knowledge_statements.id", ondelete="SET NULL")
    )
    # 被取代或撤下的日子；依据全部失效的日子。
    changed_on: Mapped[date | None] = mapped_column(Date)
    lost_on: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )


class KnowledgeCitation(Base):
    """一句由哪些条目支持。"""

    __tablename__ = "knowledge_citations"
    __table_args__ = (
        PrimaryKeyConstraint("statement_id", "item_id"),
        Index("knowledge_citations_item_idx", "item_id"),
    )
    statement_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("knowledge_statements.id", ondelete="CASCADE")
    )
    item_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("knowledge_items.id", ondelete="CASCADE")
    )


class KnowledgeRevision(Base):
    """平台对知识库的一次改动：哪一句、改前改后、为什么、哪次运行或哪位管理员改的。

    撤销也是一次新改动，不抹历史；清除条目时，历史里的正文一并清空。
    """

    __tablename__ = "knowledge_revisions"
    __table_args__ = (
        CheckConstraint(enum_check("edition", KNOWLEDGE_EDITIONS), name="edition"),
        Index("knowledge_revisions_page_idx", "edition", "page", "id"),
        Index("knowledge_revisions_statement_idx", "statement_id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    edition: Mapped[str] = mapped_column(Text)
    # 页面路径和句的编号都不设外键：页和句没了，历史还在。
    page: Mapped[str] = mapped_column(Text)
    statement_id: Mapped[int | None] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(Text)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    reason: Mapped[str] = mapped_column(Text, server_default=sql("''"))
    run_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("knowledge_runs.id", ondelete="SET NULL")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )


class KnowledgeQuery(Base):
    """AI 员工查知识库的一次搜索，保留 30 天：看哪些主题查不到、查到的有没有人打开。"""

    __tablename__ = "knowledge_queries"
    __table_args__ = (
        Index("knowledge_queries_created_idx", "created_at"),
        Index("knowledge_queries_task_idx", "task_id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    task_id: Mapped[int] = mapped_column(BigInteger)
    # 命中敏感规则的查询词不存，只存「已隐去」。
    query: Mapped[str] = mapped_column(Text)
    # 命中的页，和其中后来被打开的页。
    pages: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=sql("'{}'"))
    opened: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=sql("'{}'"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )


class KnowledgeFeedback(Base):
    """AI 员工或成员报的错：哪一句、哪一页不对，或缺了什么。只记下来，不改知识。"""

    __tablename__ = "knowledge_feedback"
    __table_args__ = (
        CheckConstraint(enum_check("status", KNOWLEDGE_FEEDBACK_STATUSES), name="status"),
        Index("knowledge_feedback_status_idx", "status", "id"),
        # 同一轮对同一处只记一次。
        Index(
            "knowledge_feedback_once_idx",
            "task_id",
            "target",
            unique=True,
            postgresql_where=sql("task_id IS NOT NULL AND target <> ''"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # AI 员工报的有 bot_id 和 task_id；成员在网页上报的只有 user_id。
    bot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    task_id: Mapped[int | None] = mapped_column(BigInteger)
    # `S-<句>` 或页面路径；缺内容时为空。句会随同步删掉，所以不设外键，并留下当时的原文。
    target: Mapped[str] = mapped_column(Text, server_default=sql("''"))
    page: Mapped[str] = mapped_column(Text, server_default=sql("''"))
    quote: Mapped[str] = mapped_column(Text, server_default=sql("''"))
    problem: Mapped[str] = mapped_column(Text)
    evidence: Mapped[str] = mapped_column(Text, server_default=sql("''"))
    status: Mapped[str] = mapped_column(Text, server_default=sql("'open'"))
    handled_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    handled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )
