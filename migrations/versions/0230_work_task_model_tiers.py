"""Work task model tiers: the coordinator picks a tier for a sub-task, the platform turns it into a
model and reasoning effort and keeps them for that sub-task's session.

Additive: nullable columns only. In the catalog, the newest Claude model of each family in use is
marked; other providers are left for the administrator to mark.
"""

import sqlalchemy as sa
from alembic import op

revision = "0230"
down_revision = "0229"
branch_labels = None
depends_on = None

TIERS = "('fast','standard','deep')"
CLAUDE = (("claude-haiku-", "fast"), ("claude-sonnet-", "standard"), ("claude-opus-", "deep"))

TASK_COLUMNS = ("tier", "tier_reason", "run_tier", "run_provider", "run_model", "run_effort")
RUN_COLUMNS = ("tier", "model", "effort", "planned_model", "planned_effort", "model_note")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("model_catalog", sa.Column("work_tier", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_model_catalog_work_tier"), "model_catalog", f"work_tier IN {TIERS}"
    )
    for name in TASK_COLUMNS:
        op.add_column("work_tasks", sa.Column(name, sa.Text(), nullable=True))
    for name in ("tier", "run_tier"):
        op.create_check_constraint(
            op.f(f"ck_work_tasks_{name}"), "work_tasks", f"{name} IN {TIERS}"
        )
    for name in RUN_COLUMNS:
        op.add_column("work_task_runs", sa.Column(name, sa.Text(), nullable=True))
    op.create_check_constraint(op.f("ck_work_task_runs_tier"), "work_task_runs", f"tier IN {TIERS}")
    for prefix, tier in CLAUDE:
        op.execute(
            sa.text(
                "UPDATE model_catalog SET work_tier = :tier WHERE provider = 'claude' AND model = ("
                " SELECT model FROM model_catalog WHERE provider = 'claude' AND NOT retired"
                " AND starts_with(model, :prefix) ORDER BY sort_order DESC, model DESC LIMIT 1)"
            ).bindparams(tier=tier, prefix=prefix)
        )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    for name in RUN_COLUMNS:
        op.drop_column("work_task_runs", name)
    for name in TASK_COLUMNS:
        op.drop_column("work_tasks", name)
    op.drop_column("model_catalog", "work_tier")
