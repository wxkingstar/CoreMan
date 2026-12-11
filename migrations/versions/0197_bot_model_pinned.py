"""AI employees can pin their model: `bots.model_pinned`. A pinned employee is never moved to
another kind of AI by the platform (automatic switching, dispatcher requests, node evacuation,
runtime rebalancing); it only goes where its current model is served, even when that means waiting
for quota.

Adds a NOT NULL boolean column with a constant default (no table rewrite). Downgrade drops it.
"""

import sqlalchemy as sa
from alembic import op

revision = "0197"
down_revision = "0196"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "bots",
        sa.Column("model_pinned", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("bots", "model_pinned")
