"""Work task signals: when a turn was woken and why, what the judge model said, and tasks nobody
is working on.

Records only, nothing reads them to decide anything. No foreign keys, so writing one never waits on
a task row's lock. Downgrade drops the records.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0227"
down_revision = "0225"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "work_task_signals",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("work_task_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "handled_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("chat_task_id", sa.BigInteger(), nullable=True),
        sa.Column("route", sa.Text(), nullable=True),
        sa.Column("probability", sa.Float(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column(
            "snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("note", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.CheckConstraint(
            "kind IN ('wake','judge','stuck')", name=op.f("ck_work_task_signals_kind")
        ),
        sa.CheckConstraint(
            "route IN ('direct','platform','model','held','shadow')",
            name=op.f("ck_work_task_signals_route"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_work_task_signals")),
    )
    op.create_index(
        "work_task_signals_task_idx", "work_task_signals", ["work_task_id", "handled_at"]
    )
    op.create_index("work_task_signals_time_idx", "work_task_signals", ["handled_at"])


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("work_task_signals")
