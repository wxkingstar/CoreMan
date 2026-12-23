"""短期附件元数据；下载使用有期限的签名链接。"""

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
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from coreman.core.db.base import Base


class StoredObject(Base):
    __tablename__ = "stored_objects"
    __table_args__ = (Index("stored_objects_expiry_idx", "expires_at"),)
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    backend: Mapped[str] = mapped_column(Text)
    storage_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    filename: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class WorkspaceArchive(Base):
    """节点转存到对象存储的一份交付物（见 coreman/core/workspace_archives.py）。

    编号同时是 `stored_objects` 的编号：对象到期被清掉时这条跟着删。
    """

    __tablename__ = "workspace_archives"
    __table_args__ = (
        Index("workspace_archives_bot_idx", "bot_id", "created_at"),
        CheckConstraint("kind IN ('file', 'tar')", name="kind"),
        CheckConstraint("state IN ('uploading', 'ready')", name="state"),
        CheckConstraint("purpose IN ('archive', 'file')", name="purpose"),
    )
    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("stored_objects.id", ondelete="CASCADE"), primary_key=True
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    # archive：节点把旧交付物转存过来；file：员工用 coreman-files 主动存的（见 workspace_files）。
    purpose: Mapped[str] = mapped_column(Text, server_default=text("'archive'"))
    # 相对工作目录的原路径，如 `outputs/poster-a`；file 是员工起的名字，如 `posters/a.png`。
    path: Mapped[str] = mapped_column(Text)
    # file：原样上传的单个文件；tar：目录打成的不压缩 tar。
    kind: Mapped[str] = mapped_column(Text)
    # uploading：分片上传中；ready：已合并、可下载。
    state: Mapped[str] = mapped_column(Text, server_default=text("'uploading'"))
    upload_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SessionState(Base):
    """一个 relay 会话的原生状态在对象存储里的一份（见 coreman/core/session_states.py）。"""

    __tablename__ = "session_states"
    __table_args__ = (
        UniqueConstraint("bot_id", "backend", "relay_session_id"),
        Index("session_states_expiry_idx", "expires_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    backend: Mapped[str] = mapped_column(Text)
    relay_session_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    # 最近一轮在哪个实例上开的：只有它能写、能取。
    relay_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    # 开过几轮、存下的内容到第几轮为止：两者相等才是最新的。
    turn: Mapped[int] = mapped_column(server_default=text("0"))
    stored_turn: Mapped[int] = mapped_column(server_default=text("0"))
    # 每存一次加一；0 表示还没存过。
    generation: Mapped[int] = mapped_column(server_default=text("0"))
    # 最近一次是哪个实例存的（节点恢复时据此判断是不是自己写的）。
    writer: Mapped[str] = mapped_column(Text, server_default=text("''"))
    # 现在有哪些文件、各多大：[{"area", "path", "size"}]。
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    # 依次应用就得到上面这些文件的对象：[{"id", "size", "sha256", "writes"}]。
    blobs: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
