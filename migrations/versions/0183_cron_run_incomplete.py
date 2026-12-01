"""`cron_runs.status` gains `incomplete`: the run finished but the agent reported that the goal
of the task was not achieved (the report was not produced, a required write was not done).

Widening the check only: the previous version never writes the new value.
"""

from __future__ import annotations

from alembic import op

revision = "0183"
down_revision = "0182"
branch_labels = None
depends_on = None

OLD = "'running', 'success', 'failed', 'skipped', 'failed_precheck'"
NEW = OLD + ", 'incomplete'"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("status", "cron_runs", type_="check")
    op.create_check_constraint("status", "cron_runs", f"status IN ({NEW})")


def downgrade() -> None:
    op.execute("UPDATE cron_runs SET status = 'success' WHERE status = 'incomplete'")
    op.execute("UPDATE cron_jobs SET last_status = 'success' WHERE last_status = 'incomplete'")
    op.drop_constraint("status", "cron_runs", type_="check")
    op.create_check_constraint("status", "cron_runs", f"status IN ({OLD})")
