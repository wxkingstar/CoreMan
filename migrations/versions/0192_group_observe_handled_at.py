"""Dispatchers remember when they last handled a group's messages.

Adds `group_observe_states.handled_at` (nullable timestamp). A dispatcher in trial mode only
listens; when someone addresses it, the turn takes everything said since `handled_at`.

Additive only: the previous version never reads it during a rolling upgrade.
"""

import sqlalchemy as sa
from alembic import op

revision = "0192"
down_revision = "0191"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "group_observe_states", sa.Column("handled_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("group_observe_states", "handled_at")
