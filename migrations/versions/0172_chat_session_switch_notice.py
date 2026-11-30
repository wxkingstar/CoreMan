"""`chat_sessions.switch_notice`: the model an automatic runtime switch moved this session's
employee to (set only when the model changed), shown once at the end of the session's next
successful reply and then cleared.

Additive only: the previous version never reads the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0172"
down_revision = "0171"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("chat_sessions", sa.Column("switch_notice", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_sessions", "switch_notice")
