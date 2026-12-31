"""Records for a knowledge base that AI employees can query: searches and reported mistakes.

Additive only. Both tables are only written once an administrator opens the knowledge base.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0234"
down_revision = "0233"
branch_labels = None
depends_on = None


def _now(name: str) -> sa.Column[object]:
    return sa.Column(
        name, sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


def _text(name: str) -> sa.Column[object]:
    return sa.Column(name, sa.Text(), nullable=False, server_default=sa.text("''"))


def _paths(name: str) -> sa.Column[object]:
    return sa.Column(
        name, postgresql.ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'")
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "knowledge_queries",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("bot_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("query", sa.Text(), nullable=False),
        _paths("pages"),
        _paths("opened"),
        _now("created_at"),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["bot_id"], ["bots.id"], ondelete="CASCADE"),
    )
    op.create_index("knowledge_queries_created_idx", "knowledge_queries", ["created_at"])
    op.create_index("knowledge_queries_task_idx", "knowledge_queries", ["task_id"])
    op.create_table(
        "knowledge_feedback",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("bot_id", sa.Uuid()),
        sa.Column("user_id", sa.Uuid()),
        sa.Column("task_id", sa.BigInteger()),
        _text("target"),
        _text("page"),
        _text("quote"),
        sa.Column("problem", sa.Text(), nullable=False),
        _text("evidence"),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'open'")),
        sa.Column("handled_by", sa.Uuid()),
        sa.Column("handled_at", sa.DateTime(timezone=True)),
        _now("created_at"),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["bot_id"], ["bots.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["handled_by"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint("status IN ('open', 'resolved', 'dismissed')", name="status"),
    )
    op.create_index("knowledge_feedback_status_idx", "knowledge_feedback", ["status", "id"])
    op.create_index(
        "knowledge_feedback_once_idx",
        "knowledge_feedback",
        ["task_id", "target"],
        unique=True,
        postgresql_where=sa.text("task_id IS NOT NULL AND target <> ''"),
    )


def downgrade() -> None:
    op.drop_table("knowledge_feedback")
    op.drop_table("knowledge_queries")
