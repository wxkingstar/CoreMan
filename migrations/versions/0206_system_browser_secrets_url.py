"""Business systems can name the internal address and service key of their browser secret endpoints.

`systems.browser_secrets_url` is the base URL CoreMan uses, server to server, to look up, redeem
and void a secret that an agent captured in the user's browser through this MCP system. It is
usually a cluster-internal address, different from the public `mcp_url`.
`systems.browser_secrets_key_enc` is the service key those endpoints require (sent as
`X-Redeem-Key`), encrypted with the platform cipher. Both are NULL for every other system.
The columns are nullable and additive: old processes neither read nor write them.
"""

import sqlalchemy as sa
from alembic import op

revision = "0206"
down_revision = "0205"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("systems", sa.Column("browser_secrets_url", sa.Text()))
    op.add_column("systems", sa.Column("browser_secrets_key_enc", sa.Text()))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("systems", "browser_secrets_key_enc")
    op.drop_column("systems", "browser_secrets_url")
