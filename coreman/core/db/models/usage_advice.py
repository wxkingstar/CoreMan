"""「给我的建议」：员工本人请求的使用复盘，一次请求一行。只有本人能看。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Text,
    Uuid,
)
from sqlalchemy import text as sql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from coreman.core.db.base import Base, enum_check

USAGE_ADVICE_STATUSES = ("pending", "running", "done", "failed")


class UsageAdvice(Base):
    __tablename__ = "usage_advice"
    __table_args__ = (
        CheckConstraint(enum_check("status", USAGE_ADVICE_STATUSES), name="status"),
        Index("usage_advice_user_idx", "user_id", "id"),
        # 一个人同时只有一份在生成。
        Index(
            "usage_advice_open_uk",
            "user_id",
            unique=True,
            postgresql_where=sql("status IN ('pending','running')"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(Text, server_default=sql("'pending'"))
    attempts: Mapped[int] = mapped_column(Integer, server_default=sql("0"))
    # 代码算出来的使用数据，见 core/usage_advice.py 的 Stats。
    stats: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 模型写的建议，见 core/usage_advice.py 的 Report。
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 失败原因代码：not_enough / no_runtime / failed。
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql("now()")
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
