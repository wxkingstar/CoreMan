"""Track personalized Feishu bot menu sync state on assistant_settings."""

import sqlalchemy as sa
from alembic import op

revision = "0216"
down_revision = "0215"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assistant_settings", sa.Column("bot_menu_synced", sa.Text()))
    op.add_column(
        "assistant_settings",
        sa.Column("bot_menu_retry_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_column("assistant_settings", "bot_menu_retry_at")
    op.drop_column("assistant_settings", "bot_menu_synced")
