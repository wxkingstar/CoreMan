"""Credential requests can deliver the submitted secret straight to a business system.

`credential_requests.deliver` holds where the value goes (system, operation, the other request
parameters and the body field that takes the value) and, once delivered, the outcome without the
value. NULL for every other request. The column is nullable and additive: old processes neither
read nor write it.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0204"
down_revision = "0203"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("credential_requests", sa.Column("deliver", postgresql.JSONB()))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("credential_requests", "deliver")
