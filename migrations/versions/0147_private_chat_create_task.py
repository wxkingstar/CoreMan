"""AI employees can propose a task from a private chat; the person confirms it on a card.

Adds the task source `chat`, the column `work_tasks.origin_bot_id` (the employee whose private chat
the task came from) and the interaction kind `work_task_create` for the pending confirmation card.
Additive only: the previous version never reads the new column, source or kind during a rolling
upgrade.
"""

import sqlalchemy as sa
from alembic import op

revision = "0147"
down_revision = "0141"
branch_labels = None
depends_on = None

KINDS_BEFORE = (
    "kind IN ('choice', 'relay_switch', 'session_switch', 'self_reminder',"
    " 'personal_schedule', 'feishu_group_write', 'systems_write', 'cloud_write',"
    " 'assistant_write', 'systems_batch', 'member_write')"
)
KINDS_AFTER = (
    "kind IN ('choice', 'relay_switch', 'session_switch', 'self_reminder',"
    " 'personal_schedule', 'feishu_group_write', 'systems_write', 'cloud_write',"
    " 'assistant_write', 'systems_batch', 'member_write', 'work_task_create')"
)
SOURCES_BEFORE = "source IN ('dispatch','web','agent','api','collaboration')"
SOURCES_AFTER = "source IN ('dispatch','web','agent','api','collaboration','chat')"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "work_tasks",
        sa.Column(
            "origin_bot_id",
            sa.Uuid(),
            sa.ForeignKey("bots.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.drop_constraint("source", "work_tasks", type_="check")
    op.create_check_constraint("source", "work_tasks", SOURCES_AFTER)
    op.drop_constraint("kind", "interaction_states", type_="check")
    op.create_check_constraint("kind", "interaction_states", KINDS_AFTER)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DELETE FROM interaction_states WHERE kind = 'work_task_create'")
    op.drop_constraint("kind", "interaction_states", type_="check")
    op.create_check_constraint("kind", "interaction_states", KINDS_BEFORE)
    op.execute("UPDATE work_tasks SET source = 'web' WHERE source = 'chat'")
    op.drop_constraint("source", "work_tasks", type_="check")
    op.create_check_constraint("source", "work_tasks", SOURCES_BEFORE)
    op.drop_column("work_tasks", "origin_bot_id")
