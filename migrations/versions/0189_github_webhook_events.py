"""GitHub webhook events wake work tasks; users can be linked to a GitHub login.

- New table `github_webhook_events`: verified deliveries (deduplicated by `X-GitHub-Delivery`)
  with a trimmed payload, processed in order by the scheduler.
- `users.github_login` (nullable, unique case-insensitively): maps a GitHub approval or
  `/merge` comment to a member.

Additive only: the previous version never reads them during a rolling upgrade.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0189"
down_revision = "0188"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "github_webhook_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("delivery_id", sa.Text(), nullable=False),
        sa.Column("event", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("repo", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("head_sha", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "pr_numbers",
            postgresql.ARRAY(sa.Integer()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("sender", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.UniqueConstraint("delivery_id", name="uq_github_webhook_events_delivery"),
    )
    op.create_index(
        "github_webhook_events_pending_idx",
        "github_webhook_events",
        ["id"],
        postgresql_where=sa.text("processed_at IS NULL"),
    )
    op.create_index("github_webhook_events_head_idx", "github_webhook_events", ["repo", "head_sha"])
    op.add_column("users", sa.Column("github_login", sa.Text(), nullable=True))
    op.create_index(
        "users_github_login_uk",
        "users",
        [sa.text("lower(github_login)")],
        unique=True,
        postgresql_where=sa.text("github_login IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index("users_github_login_uk", table_name="users")
    op.drop_column("users", "github_login")
    op.drop_index("github_webhook_events_head_idx", table_name="github_webhook_events")
    op.drop_index("github_webhook_events_pending_idx", table_name="github_webhook_events")
    op.drop_table("github_webhook_events")
