"""Automatic switching records gain the trigger `dispatcher_request`: the dispatcher queued the
switch because a member asked for it in chat and confirmed it on a card.

Widens the check constraint on `auto_switch_events.trigger`. Downgrade deletes those records.
"""

from alembic import op

revision = "0191"
down_revision = "0190"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("trigger", "auto_switch_events", type_="check")
    op.create_check_constraint(
        "trigger",
        "auto_switch_events",
        "trigger IN ('pre_turn','limit_hit','manual_evacuate','dispatcher_request')",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DELETE FROM auto_switch_events WHERE trigger = 'dispatcher_request'")
    op.drop_constraint("trigger", "auto_switch_events", type_="check")
    op.create_check_constraint(
        "trigger", "auto_switch_events", "trigger IN ('pre_turn','limit_hit','manual_evacuate')"
    )
