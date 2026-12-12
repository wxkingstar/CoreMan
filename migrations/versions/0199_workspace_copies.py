"""Old copies of working directories left on runtime nodes, and how much space directories use.

- `workspace_copies`: a copy an employee left behind on a node when it moved to another one.
  Rows made by a successful copy switch (or confirmed by an admin) are slimmed 7 days after the
  employee left and removed after 30; rows a node reported on its own (`stage = 'found'`) wait
  for an admin to confirm them.
- `workspace_usage`: the latest measurement a node reported for an employee's current directory.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0199"
down_revision = "0198"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "workspace_copies",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "bot_id", sa.Uuid(), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "relay_server_id",
            sa.Uuid(),
            sa.ForeignKey("relay_servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("working_dir", sa.Text(), nullable=False),
        sa.Column("stage", sa.Text(), server_default="full", nullable=False),
        sa.Column("source", sa.Text(), server_default="switch", nullable=False),
        sa.Column("left_at", sa.DateTime(timezone=True)),
        sa.Column("size_bytes", sa.BigInteger()),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.Text()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.UniqueConstraint("relay_server_id", "working_dir", name="uq_workspace_copies_path"),
        sa.CheckConstraint("stage IN ('found', 'full', 'slim')", name="stage"),
        sa.CheckConstraint("source IN ('switch', 'manual', 'node')", name="source"),
    )
    op.create_index("workspace_copies_due_idx", "workspace_copies", ["next_attempt_at"])
    op.create_index("workspace_copies_bot_idx", "workspace_copies", ["bot_id"])
    op.create_table(
        "workspace_usage",
        sa.Column(
            "bot_id", sa.Uuid(), sa.ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "relay_server_id",
            sa.Uuid(),
            sa.ForeignKey("relay_servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("working_dir", sa.Text(), nullable=False),
        sa.Column("usage", postgresql.JSONB(), nullable=False),
        sa.Column("measured_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("workspace_usage")
    op.drop_index("workspace_copies_bot_idx", table_name="workspace_copies")
    op.drop_index("workspace_copies_due_idx", table_name="workspace_copies")
    op.drop_table("workspace_copies")
