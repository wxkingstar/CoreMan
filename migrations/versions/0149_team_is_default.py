"""Default team for new members.

Adds `teams.is_default`; at most one team can carry it (partial unique index). Contact sync puts a
newly created member there when no department rule matches. Additive only: the previous version
never reads or writes the column during a rolling upgrade.
"""

import sqlalchemy as sa
from alembic import op

revision = "0149"
down_revision = "0148"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "teams",
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_index(
        "teams_is_default_uk",
        "teams",
        ["is_default"],
        unique=True,
        postgresql_where=sa.text("is_default"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_index("teams_is_default_uk", table_name="teams")
    op.drop_column("teams", "is_default")
