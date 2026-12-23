"""Automatic switching: a new trigger, `node_offline`, for bots moved because their node went away.

Widens the check constraint on `auto_switch_events.trigger`. Downgrade deletes those records.
"""

from alembic import op

revision = "0224"
down_revision = "0223"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("trigger", "auto_switch_events", type_="check")
    op.create_check_constraint(
        "trigger",
        "auto_switch_events",
        "trigger IN ('pre_turn','limit_hit','manual_evacuate','dispatcher_request',"
        "'seat_paused','node_offline')",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DELETE FROM auto_switch_events WHERE trigger = 'node_offline'")
    op.drop_constraint("trigger", "auto_switch_events", type_="check")
    op.create_check_constraint(
        "trigger",
        "auto_switch_events",
        "trigger IN ('pre_turn','limit_hit','manual_evacuate','dispatcher_request','seat_paused')",
    )
