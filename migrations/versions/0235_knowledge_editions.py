"""Knowledge base kept by the platform: editions of a page, revisions, and where a fact came from.

Additive. Existing pages become the `live` edition; nothing reads or writes the new columns until an
administrator starts the shadow edition. `knowledge_items` and `knowledge_runs` survive the deletion
of the AI employee that compiled them.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0235"
down_revision = "0234"
branch_labels = None
depends_on = None

ITEMS_BEFORE = "status IN ('pending', 'compiled', 'dropped', 'purged')"
ITEMS_AFTER = "status IN ('pending', 'compiled', 'dropped', 'purged', 'retracted')"
STATEMENTS_BEFORE = "status IN ('current', 'unconfirmed', 'superseded')"
STATEMENTS_AFTER = "status IN ('current', 'unconfirmed', 'superseded', 'withdrawn')"


def _bot_reference(table: str, ondelete: str) -> None:
    name = f"fk_{table}_bot_id_bots"
    op.drop_constraint(op.f(name), table, type_="foreignkey")
    op.create_foreign_key(op.f(name), table, "bots", ["bot_id"], ["id"], ondelete=ondelete)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "knowledge_pages",
        sa.Column("edition", sa.Text(), nullable=False, server_default=sa.text("'live'")),
    )
    op.add_column(
        "knowledge_pages",
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
    )
    op.add_column("knowledge_pages", sa.Column("merged_into", sa.Text()))
    op.create_check_constraint(
        "edition", "knowledge_pages", "edition IN ('live', 'shadow', 'archive')"
    )
    op.drop_constraint(op.f("uq_knowledge_pages_path"), "knowledge_pages", type_="unique")
    op.create_unique_constraint(
        op.f("uq_knowledge_pages_edition"), "knowledge_pages", ["edition", "path"]
    )
    op.add_column(
        "knowledge_statements",
        sa.Column("origin", sa.Text(), nullable=False, server_default=sa.text("'compiled'")),
    )
    for name in ("superseded_by", "disputes"):
        op.add_column("knowledge_statements", sa.Column(name, sa.BigInteger()))
        op.create_foreign_key(
            op.f(f"fk_knowledge_statements_{name}_knowledge_statements"),
            "knowledge_statements",
            "knowledge_statements",
            [name],
            ["id"],
            ondelete="SET NULL",
        )
        # Deleting a statement looks these up; most rows have neither.
        op.create_index(
            f"knowledge_statements_{name}_idx",
            "knowledge_statements",
            [name],
            postgresql_where=sa.text(f"{name} IS NOT NULL"),
        )
    op.add_column("knowledge_statements", sa.Column("changed_on", sa.Date()))
    op.add_column("knowledge_statements", sa.Column("lost_on", sa.Date()))
    op.create_check_constraint("origin", "knowledge_statements", "origin IN ('compiled', 'human')")
    op.drop_constraint("status", "knowledge_statements", type_="check")
    op.create_check_constraint("status", "knowledge_statements", STATEMENTS_AFTER)

    op.add_column(
        "knowledge_items",
        sa.Column(
            "source_parts",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.add_column("knowledge_items", sa.Column("placed", sa.Text()))
    op.add_column(
        "knowledge_items",
        sa.Column("lapsed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "knowledge_items",
        sa.Column("place_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.create_check_constraint(
        "placed", "knowledge_items", "placed IS NULL OR placed IN ('done', 'skipped', 'failed')"
    )
    op.drop_constraint("status", "knowledge_items", type_="check")
    op.create_check_constraint("status", "knowledge_items", ITEMS_AFTER)
    for table in ("knowledge_items", "knowledge_runs"):
        op.alter_column(table, "bot_id", nullable=True)
        _bot_reference(table, "SET NULL")

    op.create_table(
        "knowledge_revisions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("edition", sa.Text(), nullable=False),
        sa.Column("page", sa.Text(), nullable=False),
        sa.Column("statement_id", sa.BigInteger()),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("before", postgresql.JSONB()),
        sa.Column("after", postgresql.JSONB()),
        sa.Column("reason", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("run_id", sa.BigInteger()),
        sa.Column("user_id", sa.Uuid()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["run_id"], ["knowledge_runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint("edition IN ('live', 'shadow', 'archive')", name="edition"),
    )
    op.create_index(
        "knowledge_revisions_page_idx", "knowledge_revisions", ["edition", "page", "id"]
    )
    op.create_index("knowledge_revisions_statement_idx", "knowledge_revisions", ["statement_id"])


def downgrade() -> None:
    op.drop_table("knowledge_revisions")
    for table in ("knowledge_items", "knowledge_runs"):
        op.execute(f"DELETE FROM {table} WHERE bot_id IS NULL")
        op.alter_column(table, "bot_id", nullable=False)
        _bot_reference(table, "CASCADE")
    op.execute("UPDATE knowledge_items SET status = 'dropped' WHERE status = 'retracted'")
    op.drop_constraint("status", "knowledge_items", type_="check")
    op.create_check_constraint("status", "knowledge_items", ITEMS_BEFORE)
    op.drop_constraint("placed", "knowledge_items", type_="check")
    for name in ("lapsed", "place_attempts", "placed", "source_parts"):
        op.drop_column("knowledge_items", name)
    op.execute("DELETE FROM knowledge_pages WHERE edition <> 'live'")
    op.execute("DELETE FROM knowledge_statements WHERE status = 'withdrawn'")
    op.drop_constraint("status", "knowledge_statements", type_="check")
    op.create_check_constraint("status", "knowledge_statements", STATEMENTS_BEFORE)
    op.drop_constraint("origin", "knowledge_statements", type_="check")
    for name in ("lost_on", "changed_on", "disputes", "superseded_by", "origin"):
        op.drop_column("knowledge_statements", name)
    op.drop_constraint(op.f("uq_knowledge_pages_edition"), "knowledge_pages", type_="unique")
    op.create_unique_constraint(op.f("uq_knowledge_pages_path"), "knowledge_pages", ["path"])
    op.drop_constraint("edition", "knowledge_pages", type_="check")
    for name in ("merged_into", "version", "edition"):
        op.drop_column("knowledge_pages", name)
