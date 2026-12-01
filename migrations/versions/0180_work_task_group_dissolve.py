"""A dispatcher can ask to dissolve the task group it created; a person confirms on a card.

Adds the interaction kind `work_task_group_dissolve` for the pending confirmation card.
Additive only: the previous version never reads the new kind during a rolling upgrade.
"""

from alembic import op

revision = "0180"
down_revision = "0179"
branch_labels = None
depends_on = None

KINDS_BEFORE = (
    "kind IN ('choice', 'relay_switch', 'session_switch', 'self_reminder',"
    " 'personal_schedule', 'feishu_group_write', 'systems_write', 'cloud_write',"
    " 'assistant_write', 'systems_batch', 'member_write', 'work_task_create')"
)
KINDS_AFTER = (
    "kind IN ('choice', 'relay_switch', 'session_switch', 'self_reminder',"
    " 'personal_schedule', 'feishu_group_write', 'systems_write', 'cloud_write',"
    " 'assistant_write', 'systems_batch', 'member_write', 'work_task_create',"
    " 'work_task_group_dissolve')"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("kind", "interaction_states", type_="check")
    op.create_check_constraint("kind", "interaction_states", KINDS_AFTER)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DELETE FROM interaction_states WHERE kind = 'work_task_group_dissolve'")
    op.drop_constraint("kind", "interaction_states", type_="check")
    op.create_check_constraint("kind", "interaction_states", KINDS_BEFORE)
