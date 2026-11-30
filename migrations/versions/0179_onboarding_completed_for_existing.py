"""Mark first-run onboarding as completed on deployments that are already in use.

In use means any AI employee row (enabled or not, standard or assistant), any member who is
not the bootstrap admin, or any runtime node.

Additive only: inserts one settings row when absent; older code ignores the key.
"""

from __future__ import annotations

from alembic import op

revision = "0179"
down_revision = "0178"
branch_labels = None
depends_on = None

MARK_SQL = """
INSERT INTO settings (key, value)
SELECT 'onboarding_completed_at',
       to_jsonb(to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'))
WHERE EXISTS (SELECT 1 FROM bots)
   OR EXISTS (SELECT 1 FROM users WHERE source <> 'bootstrap')
   OR EXISTS (SELECT 1 FROM runtime_nodes)
ON CONFLICT (key) DO NOTHING
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(MARK_SQL)


def downgrade() -> None:
    op.execute("DELETE FROM settings WHERE key = 'onboarding_completed_at'")
