"""短期附件元数据；下载使用有期限的签名链接。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Text, Uuid, text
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
    )
    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("stored_objects.id", ondelete="CASCADE"), primary_key=True
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    # 相对工作目录的原路径，如 `outputs/poster-a`。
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
