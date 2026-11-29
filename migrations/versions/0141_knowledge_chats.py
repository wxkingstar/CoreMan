"""Knowledge base, phase two: `knowledge_chats` and a heartbeat on `knowledge_runs`.

`knowledge_chats` records every group the knowledge base has seen: whether an admin blocked it
(`manual`) and why the platform itself skips it (`skip_reason`, rechecked daily). The heartbeat
lets the next run tell a killed run from a live one without waiting hours. Additive only: the
previous version never reads the new table or column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0141"
down_revision = "0140"
branch_labels = None
depends_on = None

SKIPS = "skip_reason IS NULL OR skip_reason IN ('external', 'sensitive_name', 'unknown', 'solo')"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "knowledge_runs", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_table(
        "knowledge_chats",
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("chat_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("manual", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("skip_reason", sa.Text(), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("scan_from", sa.Date(), nullable=True),
        sa.Column("excluded_by", sa.Uuid(), nullable=True),
        sa.Column("excluded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["excluded_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("platform", "chat_id"),
        sa.CheckConstraint(SKIPS, name="skip_reason"),
    )


def downgrade() -> None:
    op.drop_table("knowledge_chats")
    op.drop_column("knowledge_runs", "heartbeat_at")
