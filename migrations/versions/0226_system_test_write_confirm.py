"""Test systems whose writes still need a confirmation card inside a work task.

The column has a server default and old processes neither read nor write it.
"""

import sqlalchemy as sa
from alembic import op

revision = "0226"
down_revision = "0225"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "systems",
        sa.Column(
            "test_write_confirm", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("systems", "test_write_confirm")
