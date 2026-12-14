"""Platform-held OAuth accounts for remote MCP skills (an account pool).

- `skill_mcp_pools`: a skill whose MCP server is reached through the platform with one of the
  pooled accounts, instead of each AI employee authorizing its own CLI. Its own table, like
  `global_skills`, because `skills.revision` is the optimistic lock of queued installs.
- `skill_mcp_accounts`: one authorized account each; the token and client registration are
  encrypted in `credentials_enc`. Daily call counts and a cooldown spread calls over the pool.
"""

import sqlalchemy as sa
from alembic import op

revision = "0196"
down_revision = "0195"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "skill_mcp_pools",
        sa.Column(
            "skill_id",
            sa.Uuid(),
            sa.ForeignKey("skills.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("set_by", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "set_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
    )
    op.create_table(
        "skill_mcp_accounts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "skill_id",
            sa.Uuid(),
            sa.ForeignKey("skills.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("credentials_enc", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("status", sa.Text(), server_default="active", nullable=False),
        sa.Column("cooldown_until", sa.DateTime(timezone=True)),
        sa.Column("usage_day", sa.Date()),
        sa.Column("usage_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.Column("authorized_by", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("authorized_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("status IN ('active','invalid')", name="status"),
    )
    op.create_index("skill_mcp_accounts_skill_idx", "skill_mcp_accounts", ["skill_id"])


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("skill_mcp_accounts")
    op.drop_table("skill_mcp_pools")
