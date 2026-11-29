"""`chat_sessions.rebound_from`: where a session's native files still live after a rebind-only
runtime switch.

A rebind-only switch (the employee is re-bound to another instance that sees the same working
directory, without fencing, draining or copying anything) leaves this note on every session it
could not confirm on the spot: `{"session": <relay session id>, "relay": <previous instance>,
"dir": <working directory on that instance>}`. The session's first turn on the new instance
brings the native state over (or falls back to the text continuation) and clears it. A value
whose `session` differs from `relay_session_id` is stale and ignored. Additive only: the
previous version never reads or writes the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0174"
down_revision = "0173"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("chat_sessions", sa.Column("rebound_from", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_sessions", "rebound_from")
