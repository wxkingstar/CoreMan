"""Business systems can create work tasks for people through a signed endpoint.

Adds the task source `system`, the caller and its idempotency key on `work_tasks`, and
`api_clients.task_creator_ids`: the members a caller may name as the task creator (empty: none).
Additive only: the previous version neither reads nor writes the new columns or source.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0223"
down_revision = "0222"
branch_labels = None
depends_on = None

SOURCES_BEFORE = "source IN ('dispatch','web','agent','api','collaboration','chat')"
SOURCES_AFTER = "source IN ('dispatch','web','agent','api','collaboration','chat','system')"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "api_clients",
        sa.Column(
            "task_creator_ids",
            postgresql.ARRAY(sa.Uuid()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )
    op.add_column("work_tasks", sa.Column("client_key", sa.Text(), nullable=True))
    op.add_column("work_tasks", sa.Column("client_request_id", sa.Text(), nullable=True))
    op.create_index(
        "work_tasks_client_request_idx",
        "work_tasks",
        ["client_key", "client_request_id"],
        unique=True,
        postgresql_where=sa.text("client_key IS NOT NULL"),
    )
    op.drop_constraint("source", "work_tasks", type_="check")
    op.create_check_constraint("source", "work_tasks", SOURCES_AFTER)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("UPDATE work_tasks SET source = 'web' WHERE source = 'system'")
    op.drop_constraint("source", "work_tasks", type_="check")
    op.create_check_constraint("source", "work_tasks", SOURCES_BEFORE)
    op.drop_index("work_tasks_client_request_idx", table_name="work_tasks")
    op.drop_column("work_tasks", "client_request_id")
    op.drop_column("work_tasks", "client_key")
    op.drop_column("api_clients", "task_creator_ids")
