"""Knowledge base pages in the database: pages, their statements, and the items they cite.

Additive only. The dispatcher's working directory stays the master copy for now; every run mirrors
it into these tables, so an empty table fills itself on the next run and downgrading loses nothing
but which pages an administrator hid or released.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0233"
down_revision = "0232"
branch_labels = None
depends_on = None


def _now(name: str) -> sa.Column[object]:
    return sa.Column(
        name, sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


def _words(name: str) -> sa.Column[object]:
    return sa.Column(
        name, postgresql.ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'")
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "knowledge_pages",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("visibility", sa.Text(), nullable=False, server_default=sa.text("'visible'")),
        _words("held_for"),
        _words("mentions"),
        _now("created_at"),
        _now("updated_at"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("path"),
        sa.CheckConstraint(
            "topic IN ('company', 'systems', 'roles', 'bots', 'decisions', 'playbooks', 'other')",
            name="topic",
        ),
        sa.CheckConstraint(
            "visibility IN ('visible', 'held', 'hidden', 'released')", name="visibility"
        ),
    )
    op.create_table(
        "knowledge_statements",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("page_id", sa.BigInteger(), nullable=False),
        sa.Column("section", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        _now("created_at"),
        _now("updated_at"),
        sa.ForeignKeyConstraint(["page_id"], ["knowledge_pages.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("status IN ('current', 'unconfirmed', 'superseded')", name="status"),
    )
    op.create_index(
        "knowledge_statements_page_idx", "knowledge_statements", ["page_id", "position"]
    )
    op.create_table(
        "knowledge_citations",
        sa.Column("statement_id", sa.BigInteger(), nullable=False),
        sa.Column("item_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["statement_id"], ["knowledge_statements.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["item_id"], ["knowledge_items.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("statement_id", "item_id"),
    )
    op.create_index("knowledge_citations_item_idx", "knowledge_citations", ["item_id"])


def downgrade() -> None:
    op.drop_table("knowledge_citations")
    op.drop_table("knowledge_statements")
    op.drop_table("knowledge_pages")
