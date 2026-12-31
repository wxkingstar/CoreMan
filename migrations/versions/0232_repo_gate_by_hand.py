"""Repositories without a release workflow whose merged changes are applied by hand.

The column has a server default and old processes neither read nor write it.
"""

import sqlalchemy as sa
from alembic import op

revision = "0232"
down_revision = "0231"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "repo_gates",
        sa.Column("by_hand", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("repo_gates", "by_hand")
