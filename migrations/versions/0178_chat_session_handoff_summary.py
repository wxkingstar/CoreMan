"""`chat_sessions.handoff_summary` / `handoff_summary_for`: the summary written for a session
before its first turn after its employee moved to another backend (the native session cannot
follow), and the relay session it was written for (the one left behind). That first turn gets it
instead of the raw recent conversation; both are cleared when the turn succeeds.
`handoff_summary_for` without a summary records an attempt that produced nothing, so it is not
repeated for the same carry.

Additive only: the previous version never reads the columns, and they stay NULL unless the
handoff summary endpoint is configured.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0178"
down_revision = "0177"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("chat_sessions", sa.Column("handoff_summary", sa.Text(), nullable=True))
    op.add_column("chat_sessions", sa.Column("handoff_summary_for", sa.Uuid(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_sessions", "handoff_summary_for")
    op.drop_column("chat_sessions", "handoff_summary")
