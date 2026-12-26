"""Allow users.source = service for accounts that only act through system-triggered turns."""

from alembic import op

revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_users_source"), "users", type_="check")
    op.create_check_constraint(
        "source", "users", "source IN ('sync','bootstrap','manual','service')"
    )


def downgrade() -> None:
    # 旧版本没有这种来源；账号可能建过机器人等，删不掉也不该删，改记为手动创建。
    op.execute("UPDATE users SET source = 'manual' WHERE source = 'service'")
    op.drop_constraint(op.f("ck_users_source"), "users", type_="check")
    op.create_check_constraint("source", "users", "source IN ('sync','bootstrap','manual')")
