"""`work_task_attachments`: files kept on a top-level work task (sent in the group for it, or
uploaded on the task page). The bytes live in the object store (`stored_objects`).

New table only: the previous version never reads it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0184"
down_revision = "0183"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "work_task_attachments",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column(
            "work_task_id",
            sa.BigInteger(),
            sa.ForeignKey("work_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "object_id",
            sa.Uuid(),
            sa.ForeignKey("stored_objects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("message_id", sa.Text()),
        sa.Column("file_key", sa.Text()),
        sa.Column("added_by_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("added_by_name", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("source IN ('feishu','web')", name="source"),
        sa.UniqueConstraint("work_task_id", "sha256", name="uq_work_task_attachments_task_sha256"),
    )
    op.create_index(
        "work_task_attachments_task_idx", "work_task_attachments", ["work_task_id", "id"]
    )
    op.create_index("work_task_attachments_object_idx", "work_task_attachments", ["object_id"])


def downgrade() -> None:
    op.drop_table("work_task_attachments")
