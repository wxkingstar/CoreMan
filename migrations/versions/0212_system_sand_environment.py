"""Allow business systems in Sand, which uses production data."""

from alembic import op

revision = "0212"
down_revision = "0211"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("environment", "systems", type_="check")
    op.create_check_constraint(
        "environment", "systems", "environment IN ('production', 'sand', 'test')"
    )


def downgrade() -> None:
    # 已登记仿真系统时由约束阻止降级，不能把它们静默归入线上或测试环境。
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("environment", "systems", type_="check")
    op.create_check_constraint("environment", "systems", "environment IN ('production', 'test')")
