"""一轮收尾时后面又排着一轮（有人补了话、改了要求）：它已经定下来的先留着，不办也不丢。

交付了、请了批准、报了卡住、写了还缺什么、发了确认卡或表单，都等后面那一轮看过新来的话再定：
它重新收尾就以它为准；只是答了一句，就照留着的办，不拿它答的那句当结果（见 worker 的
`_settle_turn`）。记在 `delivery` 上：后面那一轮断了重来、任务暂停再继续，都还在。

旧版本不认得这个键：回退之后，后面那一轮只答一句的，旧版本会拿那句当结果。回退前先看有没有任务的
`delivery` 里还留着它，等那几件的下一轮做完再退。
"""

from __future__ import annotations

from typing import Any

from coreman.core.db.models import WorkTask

KEY = "unsettled"


def held(row: WorkTask) -> dict[str, Any] | None:
    """`turn`：哪一轮；`event`：它的回复记在哪条经过里；`status`：它怎么结束的；`waiting`：它发出去
    的卡、表单还在等谁。"""
    found: dict[str, Any] | None = (row.delivery or {}).get(KEY)
    return found


def hold(row: WorkTask, **last: Any) -> None:
    row.delivery = {**(row.delivery or {}), KEY: last}


def drop(row: WorkTask) -> dict[str, Any] | None:
    """办了、不作数了，或任务换了人、重开了：不再留。返回原来留着的。"""
    data = dict(row.delivery or {})
    last: dict[str, Any] | None = data.pop(KEY, None)
    if last is not None:
        row.delivery = data
    return last
