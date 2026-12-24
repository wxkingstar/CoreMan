"""先记在任务上、等执行员工下一次开工一起交的话。

和暂停期间攒的话放在一起（`delivery.github_wake`，见 `github_hooks.take_wakes`、`turns.keep`）：
暂停中只记，继续推进那一轮带上；在等额度、等人办一件事时也只记，不为它另叫一轮。
"""

from __future__ import annotations

from typing import Any

from coreman.core.db.models import WorkTask
from coreman.core.work_tasks import progress
from coreman.core.work_tasks.service import now
from coreman.core.work_tasks.turns import KEPT_LIMIT


def keep(row: WorkTask, key: str, note: str) -> None:
    """记一段话；`key` 相同的只留最新一份。调用方已锁住任务这一行。"""
    data = dict(row.delivery or {})
    item: dict[str, Any] = {"at": now().isoformat(), "turn": key, "note": note[:KEPT_LIMIT]}
    if not progress.is_paused(row):
        # 带着 `tries`、没有下次时间：平台不为它单独叫一轮，下一次开工一起交（见 with_missed）。
        item["tries"] = 0
    wakes = [wake for wake in data.get("github_wake") or [] if wake.get("turn") != key]
    row.delivery = {**data, "github_wake": [*wakes, item]}
