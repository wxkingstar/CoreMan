"""Group observe drops the trial mode: `bots.group_observe` is now only `off` or `on`.

Bots in `shadow` (judge and record, never speak) switch to `on`. Past decisions keep their recorded
mode. Downgrade only widens the constraint again; bots stay as they are.
"""

from alembic import op

revision = "0191"
down_revision = "0190"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("UPDATE bots SET group_observe = 'on' WHERE group_observe = 'shadow'")
    op.drop_constraint("group_observe", "bots", type_="check")
    op.create_check_constraint("group_observe", "bots", "group_observe IN ('off','on')")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("group_observe", "bots", type_="check")
    op.create_check_constraint("group_observe", "bots", "group_observe IN ('off','shadow','on')")
