"""Knowledge base reads scheduled jobs posted to groups and business system call statistics.

Widens the `knowledge_items.source_kind` check with `cron` and `usage`. Additive only: the previous
version never writes these values during a rolling upgrade.
"""

from alembic import op

revision = "0148"
down_revision = "0147"
branch_labels = None
depends_on = None

SOURCES_BEFORE = "source_kind IN ('task', 'rules', 'catalog', 'roster', 'group')"
SOURCES_AFTER = "source_kind IN ('task', 'rules', 'catalog', 'roster', 'group', 'cron', 'usage')"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("source_kind", "knowledge_items", type_="check")
    op.create_check_constraint("source_kind", "knowledge_items", SOURCES_AFTER)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DELETE FROM knowledge_items WHERE source_kind IN ('cron', 'usage')")
    op.execute(
        "DELETE FROM settings WHERE key IN ('knowledge.cursor.cron', 'knowledge.cursor.usage')"
    )
    op.drop_constraint("source_kind", "knowledge_items", type_="check")
    op.create_check_constraint("source_kind", "knowledge_items", SOURCES_BEFORE)
