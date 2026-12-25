"""Add non-resendable, private browser file decisions."""

from alembic import op

revision = "0213"
down_revision = "0212"
branch_labels = None
depends_on = None

KINDS = (
    "'choice', 'relay_switch', 'session_switch', 'self_reminder',"
    " 'personal_schedule', 'feishu_group_write', 'systems_write', 'cloud_write',"
    " 'assistant_write', 'systems_batch', 'member_write', 'work_task_create',"
    " 'work_task_group_dissolve'"
)


def change(kinds: str) -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("kind", "interaction_states", type_="check")
    op.create_check_constraint("kind", "interaction_states", f"kind IN ({kinds})")


def upgrade() -> None:
    change(KINDS + ", 'browser_file'")


def downgrade() -> None:
    # Keep the old check from silently deleting pending decisions.
    change(KINDS)
