"""API tasks can reply to a group message.

A business system that starts a task in group delivery mode can name a Feishu message in that
group (such as the alert that triggered it); the task's messages in the group quote it.
"""

import sqlalchemy as sa
from alembic import op

revision = "0201"
down_revision = "0200"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("api_tasks", sa.Column("reply_to_message_id", sa.Text()))


def downgrade() -> None:
    op.drop_column("api_tasks", "reply_to_message_id")
