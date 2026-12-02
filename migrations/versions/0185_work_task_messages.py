"""`work_task_messages`: the group messages a work task is based on (the request, follow-ups,
files). The platform reads them back to notice recalls and edits.

New table only: the previous version never reads it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0185"
down_revision = "0184"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "work_task_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column(
            "work_task_id",
            sa.BigInteger(),
            sa.ForeignKey("work_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "bot_id", sa.Uuid(), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("event_id", sa.BigInteger()),
        sa.Column("chat_id", sa.Text(), nullable=False),
        sa.Column("message_id", sa.Text(), nullable=False),
        sa.Column("sender_pid", sa.Text()),
        sa.Column("content", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("state", sa.Text(), nullable=False, server_default=sa.text("'alive'")),
        sa.Column("alive_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("recalled_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "state IN ('alive','recalled','resent','asked','settled')", name="state"
        ),
        sa.UniqueConstraint(
            "work_task_id", "message_id", name="uq_work_task_messages_task_message"
        ),
    )
    op.create_index("work_task_messages_state_idx", "work_task_messages", ["state", "checked_at"])


def downgrade() -> None:
    op.drop_table("work_task_messages")
