"""一位员工占了它所在账号多少额度：自动切换把它换走时，在目标账号上给它预留这么多。

额度用完时，那个账号上的员工会陆续来挑去处。目标账号的用量百分比要等它们换过去干了一阵活才
涨上来，只数「来了几个人」又分不出用得多的和用得少的：一个用得多的员工顶好几个用得少的。所以
换走的时候算一下它在原账号这个窗口里用掉了几个百分点，记在切换作业上，别的员工挑去处时把这些
加到目标账号的已用量上（见 `auto_switch.spread_by_load`）。

算法只用同一个账号里的比例（它的 Token ÷ 账号上全部员工的 Token），再乘账号已用的百分比：不同
AI、不同套餐的 Token 不可比，同一个账号里的比例可比。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import ChatLog, RelayServer, RuntimeAccount, RuntimeNode
from coreman.core.relay import accounts

# 不知道用量的员工（没有对话记录、账号没有额度数据、迁出节点和调度员代换排的作业）按这么多
# 百分点预留：四分之一个窗口。偏大一些，宁可多分散。
DEFAULT_WEIGHT = 25.0
# 算出来的预留量落在这个范围里：再小的员工也占一点，一位员工不会超过一整个窗口。
MIN_WEIGHT, MAX_WEIGHT = 1.0, 100.0
_WINDOWS = (("5h", timedelta(hours=5)), ("7d", timedelta(days=7)))


def token_sum() -> Any:
    """一条对话记录的 Token 合计（四类相加，没上报的按 0）。"""
    return (
        func.coalesce(ChatLog.input_tokens, 0)
        + func.coalesce(ChatLog.output_tokens, 0)
        + func.coalesce(ChatLog.cache_read_tokens, 0)
        + func.coalesce(ChatLog.cache_creation_tokens, 0)
    )


def _binding_window(state: dict[str, Any], now: datetime) -> tuple[float, datetime] | None:
    """两个窗口里用得多的那个：它的已用百分比和开始时间。重置时间已过的读数是上一个周期的，
    不算；两个窗口都没有数为 None。"""
    found: tuple[float, datetime] | None = None
    for name, span in _WINDOWS:
        used = state.get(f"rate_limit_{name}_used_pct")
        if used is None:
            continue
        reset = state.get(f"rate_limit_{name}_resets_at")
        if reset is not None and reset <= now:
            continue
        start = max(reset - span, now - span) if reset is not None else now - span
        if found is None or float(used) > found[0]:
            found = (float(used), start)
    return found


async def weight(
    session: AsyncSession, bot_id: uuid.UUID, relay: RelayServer, now: datetime
) -> float | None:
    """这位员工在 `relay` 当前席位的账号上、用得多的那个窗口里用掉的百分点；算不出来为 None。

    账号按当前席位算，同一个账号的几个实例合在一起。只读。
    """
    node = await session.get(RuntimeNode, relay.runtime_node_id) if relay.runtime_node_id else None
    provider = relay.model_provider
    key = accounts.seat_ref(node, provider, None).account
    row = await session.get(RuntimeAccount, (provider, key)) if key else None
    state = (
        accounts.account_state(row)
        if row is not None and row.observation is not None
        else accounts.relay_state(relay)
    )
    window = _binding_window(state, now)
    if window is None:
        return None
    used, start = window
    relay_ids = set(await accounts.instances_on(session, provider, key)) if key else set()
    relay_ids.add(relay.id)
    mine, total = (
        await session.execute(
            select(
                func.coalesce(func.sum(token_sum()).filter(ChatLog.bot_id == bot_id), 0),
                func.coalesce(func.sum(token_sum()), 0),
            ).where(ChatLog.relay_server_id.in_(relay_ids), ChatLog.request_at >= start)
        )
    ).one()
    if not total:
        return None
    return round(min(MAX_WEIGHT, max(MIN_WEIGHT, float(mine) / float(total) * used)), 1)
