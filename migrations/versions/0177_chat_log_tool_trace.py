"""`chat_logs.tool_trace`: what the agent did in a turn, as `[{"tool", "target"}]` — the tool name
and a short target (a file path, the start of a command or a query), never tool output.

A switch to another backend cannot carry the native session; the handoff summary written for the
new session is built from these traces together with the questions and answers. Additive only:
the previous version never reads the column, and rows written before it stay NULL.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0177"
down_revision = "0176"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("chat_logs", sa.Column("tool_trace", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_logs", "tool_trace")
