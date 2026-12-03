"""Per-bot automatic runtime switching gains `same_model`: switch only to another seat on the same
node or to a runtime of the same AI that serves the bot's current model.

Widens the check constraint on `bots.auto_switch`. The previous version reads an unknown value as
`on`, so set no bot to `same_model` until every API and worker runs this version.
Downgrade turns `same_model` back into `seat_only`, the closest narrower setting.
"""

from alembic import op

revision = "0188"
down_revision = "0187"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("auto_switch", "bots", type_="check")
    op.create_check_constraint(
        "auto_switch", "bots", "auto_switch IN ('on','same_model','seat_only','off')"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("UPDATE bots SET auto_switch = 'seat_only' WHERE auto_switch = 'same_model'")
    op.drop_constraint("auto_switch", "bots", type_="check")
    op.create_check_constraint("auto_switch", "bots", "auto_switch IN ('on','seat_only','off')")
