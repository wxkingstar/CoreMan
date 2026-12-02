"""Background phases of task turns: silent runs and the result handed back to the task.

Adds three columns to `background_runs`:
- `silent` (boolean, default false): the turn that started it replies to nobody (a subtask turn
  whose result goes back to the leading task); completion turns, the card and the end notice
  are not sent to the chat.
- `handback` (boolean, default false): the turn belongs to a work task and its result was held
  back when the phase began; when the phase ends, the platform settles the task with it.
- `result_text` (nullable text): the latest completion turn of the phase, handed back at the end.

Additive only: the previous version never reads them during a rolling upgrade.
"""

import sqlalchemy as sa
from alembic import op

revision = "0187"
down_revision = "0186"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "background_runs",
        sa.Column("silent", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "background_runs",
        sa.Column("handback", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column("background_runs", sa.Column("result_text", sa.Text(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("background_runs", "result_text")
    op.drop_column("background_runs", "handback")
    op.drop_column("background_runs", "silent")
