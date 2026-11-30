"""`bots.workspace_env_note`: dependency directories (node_modules, virtualenvs) that did not
travel with the employee's last runtime switch, bound to the instance and directory it switched
to. The worker mentions them once at the start of each session's next turn so the agent
reinstalls them itself.

Additive only: the previous version never reads the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0176"
down_revision = "0175"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("bots", sa.Column("workspace_env_note", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("bots", "workspace_env_note")
