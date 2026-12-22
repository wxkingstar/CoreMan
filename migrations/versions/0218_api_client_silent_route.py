"""Allow a group route without a group: the client runs the bot as the service account, silently."""

import sqlalchemy as sa
from alembic import op

revision = "0218"
down_revision = "0217"
branch_labels = None
depends_on = None

TABLE = "api_client_group_routes"
INDEX = "uq_api_client_group_routes_silent"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.alter_column(TABLE, "chat_id", existing_type=sa.Text(), nullable=True)
    op.create_index(
        INDEX,
        TABLE,
        ["client_key", "bot_id"],
        unique=True,
        postgresql_where=sa.text("chat_id IS NULL"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index(INDEX, table_name=TABLE)
    # 旧版本不认识没有群的配置：删掉，不留半截数据。
    op.execute(f"DELETE FROM {TABLE} WHERE chat_id IS NULL")
    op.alter_column(TABLE, "chat_id", existing_type=sa.Text(), nullable=False)
