"""Runtime seats can be paused: `relay_servers.paused_seats` lists the seats an administrator took
out of service. An instance whose current seat is paused takes no new bots, and the bots on it are
moved away through automatic switching, recorded with the new trigger `seat_paused`.

Adds a nullable column and widens the check constraint on `auto_switch_events.trigger`.
Downgrade deletes those records and drops the column.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0195"
down_revision = "0194"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("relay_servers", sa.Column("paused_seats", postgresql.ARRAY(sa.Text())))
    op.drop_constraint("trigger", "auto_switch_events", type_="check")
    op.create_check_constraint(
        "trigger",
        "auto_switch_events",
        "trigger IN ('pre_turn','limit_hit','manual_evacuate','dispatcher_request','seat_paused')",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DELETE FROM auto_switch_events WHERE trigger = 'seat_paused'")
    op.drop_constraint("trigger", "auto_switch_events", type_="check")
    op.create_check_constraint(
        "trigger",
        "auto_switch_events",
        "trigger IN ('pre_turn','limit_hit','manual_evacuate','dispatcher_request')",
    )
    op.drop_column("relay_servers", "paused_seats")
