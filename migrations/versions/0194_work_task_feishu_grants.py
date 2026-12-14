"""Work task Feishu grants: a person lets an AI employee act as them on Feishu docs in one task.

Adds `work_task_feishu_grants`. Nothing reads it until an employee asks for a grant, so an empty
table changes nothing.

Additive only: the previous version never reads it during a rolling upgrade.
"""

import sqlalchemy as sa
from alembic import op

revision = "0194"
down_revision = "0193"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "work_task_feishu_grants",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), primary_key=True),
        sa.Column(
            "root_id",
            sa.BigInteger(),
            sa.ForeignKey("work_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "work_task_id",
            sa.BigInteger(),
            sa.ForeignKey("work_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "bot_id", sa.Uuid(), sa.ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("chat_id", sa.Text(), nullable=False),
        sa.Column("purpose", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'asked'"), nullable=False),
        sa.Column("reason", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("open_id", sa.Text(), nullable=True),
        sa.Column("platform_user_id", sa.Text(), nullable=True),
        sa.Column("tenant_key", sa.Text(), nullable=True),
        sa.Column(
            "click_task_id",
            sa.BigInteger(),
            sa.ForeignKey("tasks.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('asked', 'authorizing', 'active', 'declined', 'expired', 'failed')",
            name="ck_work_task_feishu_grants_status",
        ),
    )
    op.create_index(
        "work_task_feishu_grants_live_idx",
        "work_task_feishu_grants",
        ["root_id", "bot_id", "user_id"],
        postgresql_where=sa.text("status IN ('asked', 'authorizing', 'active')"),
    )
    op.create_index(
        "work_task_feishu_grants_pending_idx",
        "work_task_feishu_grants",
        ["status", "expires_at"],
        postgresql_where=sa.text("status IN ('asked', 'authorizing')"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("work_task_feishu_grants")
