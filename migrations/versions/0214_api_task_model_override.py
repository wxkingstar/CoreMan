"""Add per-turn model override columns to api_tasks."""

import sqlalchemy as sa
from alembic import op

revision = "0214"
down_revision = "0213"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("api_tasks", sa.Column("requested_model", sa.Text(), nullable=True))
    op.add_column("api_tasks", sa.Column("effective_model", sa.Text(), nullable=True))
    op.add_column(
        "api_tasks",
        sa.Column("model_overridden", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "api_tasks",
        sa.Column("model_fallback", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("api_tasks", sa.Column("model_fallback_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("api_tasks", "model_fallback_reason")
    op.drop_column("api_tasks", "model_fallback")
    op.drop_column("api_tasks", "model_overridden")
    op.drop_column("api_tasks", "effective_model")
    op.drop_column("api_tasks", "requested_model")
