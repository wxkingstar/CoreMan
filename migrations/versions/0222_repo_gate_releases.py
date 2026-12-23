"""Repo gates: which workflow releases a repository to each environment, in order.

Adds `repo_gates.releases`, a list of `{env, workflow, inputs}`. Empty means the platform does not
release the repository itself, which is the previous behaviour.

Additive only: the previous version never reads it during a rolling upgrade.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0222"
down_revision = "0221"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "repo_gates",
        sa.Column(
            "releases",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("repo_gates", "releases")
