"""`bots.workspace_eta`: when a runtime switch in progress is expected to finish. Set once the
second (fenced) pass of an incremental workspace sync knows how much is left to transfer; the
gateway uses it to tell people roughly how long their queued message will wait.

Additive only: the previous version never reads the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0154"
down_revision = "0153"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("bots", sa.Column("workspace_eta", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("bots", "workspace_eta")
