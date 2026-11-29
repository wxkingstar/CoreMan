"""`chat_sessions.mirrored_session_id`: the relay session whose latest turn the runtime node
acknowledged it would mirror into the working directory (`.coreman-state/`).

A later phase reads it to decide, without asking any node, whether a session can simply be
re-bound to another instance that sees the same directory. NULL, or a value different from
`relay_session_id`, means "not known to be mirrored". Additive only: the previous version never
reads or writes the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0144"
down_revision = "0143"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("chat_sessions", sa.Column("mirrored_session_id", sa.Uuid(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_sessions", "mirrored_session_id")
