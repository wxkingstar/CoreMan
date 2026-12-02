"""Task groups remember their owners; development work keeps the tech owner as principal.

Adds two columns to `work_tasks`:
- `owners` (nullable JSONB): on a group task, the requirement owner and the tech owner
  (`{"requirement": {"id", "name"}, "tech": {"id", "name"}}`).
- `principal_pinned` (boolean, default false): the principal does not change when someone else
  follows up; development subtasks of a task group act as the tech owner.

Additive only: the previous version never reads them during a rolling upgrade.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0186"
down_revision = "0185"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("work_tasks", sa.Column("owners", postgresql.JSONB(), nullable=True))
    op.add_column(
        "work_tasks",
        sa.Column(
            "principal_pinned", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("work_tasks", "principal_pinned")
    op.drop_column("work_tasks", "owners")
