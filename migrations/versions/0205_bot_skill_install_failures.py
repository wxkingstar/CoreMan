"""Count consecutive failed installs of a skill on an AI employee.

`bot_skills.install_failures` goes up by one each time an install ends as failed and back to
zero when one succeeds. The automatic retry of a failed global skill install waits longer the
higher it is. The column has a server default: old processes neither read nor write it, and
rows that failed before this migration start at zero.
"""

import sqlalchemy as sa
from alembic import op

revision = "0205"
down_revision = "0204"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "bot_skills",
        sa.Column("install_failures", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("bot_skills", "install_failures")
