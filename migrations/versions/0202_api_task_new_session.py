"""API tasks in group delivery mode can run in a session of their own.

A business system can ask a group delivery task to run in a new session instead of the group's
main session, so it neither waits behind nor adds to the group's conversation.
"""

import sqlalchemy as sa
from alembic import op

revision = "0202"
down_revision = "0201"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "api_tasks",
        sa.Column("new_session", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("api_tasks", "new_session")
