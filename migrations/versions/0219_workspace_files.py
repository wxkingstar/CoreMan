"""Files an AI employee stores on purpose share the workspace archive table."""

import sqlalchemy as sa
from alembic import op

revision = "0219"
down_revision = "0218"
branch_labels = None
depends_on = None

TABLE = "workspace_archives"
CHECK = "ck_workspace_archives_purpose"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        TABLE, sa.Column("purpose", sa.Text(), server_default=sa.text("'archive'"), nullable=False)
    )
    op.create_check_constraint(op.f(CHECK), TABLE, "purpose IN ('archive', 'file')")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint(op.f(CHECK), TABLE, type_="check")
    op.drop_column(TABLE, "purpose")
