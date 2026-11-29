"""`runtime_accounts`: usage quota kept per signed-in account (provider + account).

Quota belongs to the account a seat is signed in to, not to the runtime instance: the same account
on another node, or on a standby seat, shares one row. `relay_servers.rate_limit_*` and
`quota_observation` stay and become a projection of the active seat's account. Rows are created
on the first quota report or limit hit; nothing is backfilled here. Additive only: the previous
version never reads the table.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0142"
down_revision = "0141"
branch_labels = None
depends_on = None


def _time(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "runtime_accounts",
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("account", sa.Text(), nullable=False),
        sa.Column("plan_type", sa.Text(), nullable=True),
        sa.Column("five_hour_used_pct", sa.Numeric(5, 2), nullable=True),
        _time("five_hour_resets_at"),
        _time("five_hour_observed_at"),
        sa.Column("seven_day_used_pct", sa.Numeric(5, 2), nullable=True),
        _time("seven_day_resets_at"),
        _time("seven_day_observed_at"),
        _time("probed_at"),
        sa.Column("observation", postgresql.JSONB(), nullable=True),
        _time("exhausted_until"),
        _time("last_limit_hit_at"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("provider", "account"),
    )


def downgrade() -> None:
    op.drop_table("runtime_accounts")
