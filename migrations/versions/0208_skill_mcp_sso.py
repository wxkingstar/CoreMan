"""Per-speaker MCP configuration and the snapshot accepted at installation."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0208"
down_revision = "0207"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "systems",
        sa.Column(
            "managed_mcp_skill_id", sa.Uuid(), sa.ForeignKey("skills.id", ondelete="SET NULL")
        ),
    )
    for table in ("skills", "bot_skills"):
        op.add_column(table, sa.Column("mcp_sso", JSONB()))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("systems", "managed_mcp_skill_id")
    for table in ("bot_skills", "skills"):
        op.drop_column(table, "mcp_sso")
