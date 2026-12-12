"""History of runtime account quota readings.

`runtime_accounts` keeps only the latest reading of each account. This table keeps every change
over time (both windows' used percentage and reset time), so runtime rebalancing can work out how
much of the 7-day quota one full 5-hour window uses. Rows past the retention period are removed
by the scheduler.
"""

import sqlalchemy as sa
from alembic import op

revision = "0200"
down_revision = "0199"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "runtime_account_readings",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("account", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("five_hour_used_pct", sa.Numeric(5, 2)),
        sa.Column("five_hour_resets_at", sa.DateTime(timezone=True)),
        sa.Column("seven_day_used_pct", sa.Numeric(5, 2)),
        sa.Column("seven_day_resets_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "runtime_account_readings_account_idx",
        "runtime_account_readings",
        ["provider", "account", "observed_at"],
    )
    op.create_index(
        "runtime_account_readings_observed_idx", "runtime_account_readings", ["observed_at"]
    )


def downgrade() -> None:
    op.drop_table("runtime_account_readings")
