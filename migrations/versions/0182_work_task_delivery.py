"""Development tasks record how far they got toward release.

Adds the nullable JSONB column `work_tasks.delivery`: current stage, PR and release links, the live
version, approvers and the stage history. Additive only: the previous version never reads it.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0182"
down_revision = "0181"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("work_tasks", sa.Column("delivery", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("work_tasks", "delivery")
