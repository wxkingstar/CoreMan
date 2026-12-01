"""Tasks led by a dispatcher record their goal kind: an operation or a development change.

Adds the nullable column `work_tasks.goal_kind` (`operation` | `development`). Additive only: the
previous version never reads it during a rolling upgrade.
"""

import sqlalchemy as sa
from alembic import op

revision = "0181"
down_revision = "0180"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("work_tasks", sa.Column("goal_kind", sa.Text(), nullable=True))
    op.create_check_constraint(
        "goal_kind", "work_tasks", "goal_kind IS NULL OR goal_kind IN ('operation','development')"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("goal_kind", "work_tasks", type_="check")
    op.drop_column("work_tasks", "goal_kind")
