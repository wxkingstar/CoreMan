"""Deliverables a runtime node moved from an employee's working directory to object storage.

- `workspace_archives`: one per archived entry (`outputs/poster-a` and the like). Its id is also
  the id of the `stored_objects` row holding the object, so the row goes away with the object
  when it expires (30 days after the upload completed).
"""

import sqlalchemy as sa
from alembic import op

revision = "0197"
down_revision = "0196"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "workspace_archives",
        sa.Column(
            "id",
            sa.Uuid(),
            sa.ForeignKey("stored_objects.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "bot_id", sa.Uuid(), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), server_default="uploading", nullable=False),
        sa.Column("upload_id", sa.Text()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("kind IN ('file', 'tar')", name="kind"),
        sa.CheckConstraint("state IN ('uploading', 'ready')", name="state"),
    )
    op.create_index("workspace_archives_bot_idx", "workspace_archives", ["bot_id", "created_at"])


def downgrade() -> None:
    op.drop_index("workspace_archives_bot_idx", table_name="workspace_archives")
    op.drop_table("workspace_archives")
