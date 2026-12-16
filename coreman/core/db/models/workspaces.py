"""工作目录在节点上的占用：换走之后留下的旧副本、当前目录的占用测量。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from coreman.core.db.base import Base

COPY_STAGES = ("found", "full", "slim")
COPY_SOURCES = ("switch", "manual", "node")


class WorkspaceCopy(Base):
    """员工换到别的节点之后留在原节点上的那份工作目录（见 coreman/core/bots/stale_copies.py）。

    `stage`：`full` 原样留着、到期瘦身；`slim` 已瘦身、到期删除；`found` 是节点自己报上来的、
    平台没有它的换走记录，等管理员确认之后才处理。删除之后这条记录跟着删。
    """

    __tablename__ = "workspace_copies"
    __table_args__ = (
        UniqueConstraint("relay_server_id", "working_dir", name="uq_workspace_copies_path"),
        Index("workspace_copies_due_idx", "next_attempt_at"),
        Index("workspace_copies_bot_idx", "bot_id"),
        CheckConstraint("stage IN ('found', 'full', 'slim')", name="stage"),
        CheckConstraint("source IN ('switch', 'manual', 'node')", name="source"),
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    relay_server_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("relay_servers.id", ondelete="CASCADE")
    )
    working_dir: Mapped[str] = mapped_column(Text)
    stage: Mapped[str] = mapped_column(Text, server_default=text("'full'"))
    # switch：复制换走成功时平台登记的；manual：管理员登记的；node：节点报上来的。
    source: Mapped[str] = mapped_column(Text, server_default=text("'switch'"))
    # 员工离开这份目录的时刻；瘦身与删除的期限从它算起。
    left_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 节点最近一次量到的占用。
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # 下一步（瘦身或删除）最早什么时候做；节点报上来的 `found` 是下次探测是不是共享盘上的同一份
    # 的时间（为空：还没探过）。
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class WorkspaceUsage(Base):
    """节点最近一次量到的员工当前工作目录的占用（见 coreman/core/bots/workspace_usage.py）。"""

    __tablename__ = "workspace_usage"
    bot_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True
    )
    relay_server_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("relay_servers.id", ondelete="CASCADE")
    )
    working_dir: Mapped[str] = mapped_column(Text)
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB)
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
