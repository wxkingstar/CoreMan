"""账号还剩多少额度：自动切换据此判断「这个账号现在能不能接活」。

四种结论：`ok` 可用、`tight` 紧张（过了预警线但没用完）、`exhausted` 用完（带预计恢复时间）、
`unknown` 不知道（没有任何观测）。只读一份额度状态，不连库。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from coreman.core.chat.rate_limit import WARN_5H_PCT, WARN_7D_PCT
from coreman.core.db.models import RelayServer, RuntimeAccount
from coreman.core.relay import accounts

State = Literal["ok", "tight", "exhausted", "unknown"]
# 用量到这个百分比、重置时间又在未来：这个窗口用完了。
FULL_PCT = 100.0
# 没有额度数据的 AI：只能靠撞限知道用完了，没撞过限就按可用算。
UNMETERED = ("opencode",)


@dataclass(frozen=True)
class Capacity:
    """`until` 只在用完时有：预计恢复的时间。`used` 是两个窗口里较高的用量，没有数为 None。"""

    state: State
    until: datetime | None = None
    used: float | None = None


def capacity(
    state: Mapping[str, Any] | None,
    exhausted_until: datetime | None,
    now: datetime,
    *,
    metered: bool = True,
) -> Capacity:
    """一份额度状态（键名同实例上的额度列）加上「已知用完到什么时候」→ 结论。

    - 重置时间已过的窗口按 0% 算：那是上一个周期的读数。
    - 用完：`exhausted_until` 还没到，或某个窗口用量到 100% 且重置时间在未来。几处同时成立时
      恢复时间取最晚的那个。
    - 紧张：5 小时到 90% 或 7 天到 95%（与聊天里的额度提醒同一条线）。
    - 两个窗口都没有数：有额度数据的 AI 算不知道，没有额度数据的 AI（OpenCode）算可用。
    """
    blocked = [exhausted_until] if exhausted_until is not None and exhausted_until > now else []
    readings: list[tuple[float, float]] = []
    for name, warn in (("5h", WARN_5H_PCT), ("7d", WARN_7D_PCT)):
        raw = (state or {}).get(f"rate_limit_{name}_used_pct")
        if raw is None:
            continue
        reset = (state or {}).get(f"rate_limit_{name}_resets_at")
        used = 0.0 if reset is not None and reset <= now else float(raw)
        if used >= FULL_PCT and reset is not None:
            blocked.append(reset)
        readings.append((used, float(warn)))
    highest = max((used for used, _ in readings), default=None)
    if blocked:
        return Capacity("exhausted", max(blocked), highest)
    if not readings:
        return Capacity("unknown" if metered else "ok")
    if any(used >= warn for used, warn in readings):
        return Capacity("tight", None, highest)
    return Capacity("ok", None, highest)


def of_account(
    account: RuntimeAccount | None,
    provider: str,
    now: datetime,
    *,
    relay: RelayServer | None = None,
) -> Capacity:
    """一个账号的余量。账号行还没有观测（刚升级、节点没报账号）而它正是 `relay` 当前席位的
    账号时，用实例额度列上的数：单席位节点的额度一直只记在那里。"""
    state: Mapping[str, Any] | None = None
    if account is not None and account.observation is not None:
        state = accounts.account_state(account)
    elif relay is not None:
        state = accounts.relay_state(relay)
    until = account.exhausted_until if account is not None else None
    return capacity(state, until, now, metered=provider not in UNMETERED)
