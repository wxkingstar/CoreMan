"""Centrally published assistant skills, MCP rules and per-turn delivery scope."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0207"
down_revision = "0206"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "assistant_settings",
        sa.Column("managed_extensions", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "assistant_transcripts",
        sa.Column("managed", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("assistant_transcripts", sa.Column("pending_extensions", JSONB))
    op.create_table(
        "assistant_releases",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("skill_id", sa.Uuid(), sa.ForeignKey("skills.id", ondelete="CASCADE")),
        sa.Column("system_key", sa.Text(), sa.ForeignKey("systems.key", ondelete="CASCADE")),
        sa.Column("published", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("source_version", sa.Integer()),
        sa.Column("background", sa.Boolean(), nullable=False),
        sa.Column("tools", JSONB, nullable=False),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("expanded", sa.Integer(), nullable=False),
        sa.Column("archive", sa.LargeBinary()),
        sa.Column("set_by", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "set_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.CheckConstraint("(skill_id IS NULL) <> (system_key IS NULL)", name="target"),
        sa.UniqueConstraint("skill_id", "published"),
        sa.UniqueConstraint("system_key", "published"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("assistant_releases")
    op.drop_column("assistant_transcripts", "pending_extensions")
    op.drop_column("assistant_transcripts", "managed")
    op.drop_column("assistant_settings", "managed_extensions")
