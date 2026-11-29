"""Automatic runtime switching, part one: the per-bot switch `bots.auto_switch`, what a switch
learned about two nodes sharing a working directory (`runtime_node_links`), and the decision log
(`auto_switch_events`).

Additive only: the previous version never reads the new column or tables, and existing bots get
the default `on` (the platform-wide setting `auto_switch_mode` decides whether anything happens).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0143"
down_revision = "0142"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "runtime_node_links",
        sa.Column("node_a", sa.Uuid(), nullable=False),
        sa.Column("node_b", sa.Uuid(), nullable=False),
        sa.Column("shared", sa.Boolean(), nullable=False),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["node_a"], ["runtime_nodes.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["node_b"], ["runtime_nodes.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("node_a", "node_b"),
    )
    op.create_table(
        "auto_switch_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("bot_id", sa.Uuid(), nullable=False),
        sa.Column("trigger", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("from_relay_id", sa.Uuid(), nullable=True),
        sa.Column("from_seat_id", sa.Text(), nullable=True),
        sa.Column("from_account", sa.Text(), nullable=True),
        sa.Column("tier", sa.SmallInteger(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=True),
        sa.Column("target_relay_id", sa.Uuid(), nullable=True),
        sa.Column("target_seat_id", sa.Text(), nullable=True),
        sa.Column("target_account", sa.Text(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("lossy", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "detail",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("resume_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("trigger IN ('pre_turn','limit_hit','manual_evacuate')", name="trigger"),
        sa.CheckConstraint("mode IN ('observe','on')", name="mode"),
        sa.CheckConstraint(
            "outcome IN ('observed','switched','waiting','failed','skipped')", name="outcome"
        ),
        sa.CheckConstraint("kind IS NULL OR kind IN ('seat','relay')", name="kind"),
        sa.ForeignKeyConstraint(["bot_id"], ["bots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("auto_switch_events_bot_idx", "auto_switch_events", ["bot_id", "id"])
    op.create_index("auto_switch_events_created_idx", "auto_switch_events", ["created_at"])
    # 改 bots 要 ACCESS EXCLUSIVE：放在最后，锁只拿到事务结束为止。
    op.add_column(
        "bots",
        sa.Column("auto_switch", sa.Text(), nullable=False, server_default=sa.text("'on'")),
    )
    op.create_check_constraint("auto_switch", "bots", "auto_switch IN ('on','seat_only','off')")


def downgrade() -> None:
    op.drop_constraint("auto_switch", "bots", type_="check")
    op.drop_column("bots", "auto_switch")
    op.drop_index("auto_switch_events_created_idx", table_name="auto_switch_events")
    op.drop_index("auto_switch_events_bot_idx", table_name="auto_switch_events")
    op.drop_table("auto_switch_events")
    op.drop_table("runtime_node_links")
