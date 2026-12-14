"""Feishu gateway hand-off: a stopping gateway asks another one to connect first.

Adds `handoff_requested_at` to `bot_leases` and `app_leases`. While it is set, another live gateway
may take the lease although the holder's heartbeat is fresh; taking or releasing the lease clears
it. Older gateways never set it and ignore it, so the column can land before or after the code.
"""

import sqlalchemy as sa
from alembic import op

revision = "0190"
down_revision = "0189"
branch_labels = None
depends_on = None

TABLES = ("bot_leases", "app_leases")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table in TABLES:
        op.add_column(
            table, sa.Column("handoff_requested_at", sa.DateTime(timezone=True), nullable=True)
        )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for table in TABLES:
        op.drop_column(table, "handoff_requested_at")
