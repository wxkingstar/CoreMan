"""Personal assistants can be provisioned without access to the owner's messages.

`feishu_personal_grants.message_range` accepts a fourth value, `none`: no chat or message
permission is requested and the platform does not watch messages. The owner picks the range
on the provisioning card, kept in `assistant_lifecycles.message_range` until the grant starts.
`assistant_settings.cold_start_messages_at` records when the message-related onboarding steps
were done, so that an owner who grants messages later is only asked those; it is backfilled
for assistants that already finished onboarding.

New columns are nullable or have a server default; old processes neither read nor write them.
Downgrade moves `none` grants back to `all`: their tokens still carry no message permission,
so those owners have to authorize again.
"""

import sqlalchemy as sa
from alembic import op

revision = "0203"
down_revision = "0202"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("message_range", "feishu_personal_grants", type_="check")
    op.create_check_constraint(
        "message_range",
        "feishu_personal_grants",
        "message_range IN ('all', 'group', 'p2p', 'none')",
    )
    op.add_column(
        "assistant_lifecycles",
        sa.Column("message_range", sa.Text(), nullable=False, server_default=sa.text("'all'")),
    )
    op.create_check_constraint(
        "message_range",
        "assistant_lifecycles",
        "message_range IN ('all', 'group', 'p2p', 'none')",
    )
    op.add_column(
        "assistant_settings",
        sa.Column("cold_start_messages_at", sa.DateTime(timezone=True)),
    )
    op.execute(
        "UPDATE assistant_settings SET cold_start_messages_at = cold_start_done_at "
        "WHERE cold_start_done_at IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("assistant_settings", "cold_start_messages_at")
    op.drop_column("assistant_lifecycles", "message_range")
    op.execute(
        "UPDATE feishu_personal_grants SET message_range = 'all' WHERE message_range = 'none'"
    )
    op.drop_constraint("message_range", "feishu_personal_grants", type_="check")
    op.create_check_constraint(
        "message_range", "feishu_personal_grants", "message_range IN ('all', 'group', 'p2p')"
    )
