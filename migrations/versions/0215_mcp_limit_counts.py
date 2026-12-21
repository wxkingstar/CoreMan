"""Track per-account MCP rate limits separately from tool usage."""

import sqlalchemy as sa
from alembic import op

revision = "0215"
down_revision = "0214"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("skill_mcp_accounts", sa.Column("last_limited_at", sa.DateTime(timezone=True)))
    op.add_column(
        "skill_mcp_accounts",
        sa.Column("limited_count", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("skill_mcp_accounts", "limited_count")
    op.drop_column("skill_mcp_accounts", "last_limited_at")
