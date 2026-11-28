"""运行时账号：席位 → 账号的解析、账号的额度行，以及它在实例额度列上的投影。

额度属于席位登录的账号。节点在心跳的 capabilities.<AI>.seats 里上报各席位的账号，平台据此把
「节点 + AI + 席位」解析成账号，额度写在 `runtime_accounts`；实例上的 rate_limit_* 与
quota_observation 只是当前席位账号的投影，读这些列的地方不用改。

加锁顺序（所有事务一致，避免死锁）：账号行（多行时按账号排序）→ 实例行（按 id）。
"""

from __future__ import annotations

from dataclasses import dataclass

from coreman.core.db.models import RuntimeNode


@dataclass(frozen=True)
class SeatRef:
    """一个席位登录的账号。`account` 是记额度用的键（小写；读不到为空串），`active` 表示它是不是
    节点上的当前席位，`name` 是给人看的账号。

    Claude、Codex 的键就是小写邮箱，`name` 与它相同。OpenCode 节点只报服务商名，同名的几个席位
    各用各的 API Key、额度互不相干，所以键按席位区分（`服务商名#节点 id:席位 id`），`name` 仍是
    节点报的服务商名：界面、接口、命令行里只出现 `name`，不出现键。
    """

    account: str
    active: bool
    name: str


def _norm(value: object) -> str:
    return str(value or "").strip().casefold()


def seat_ref(node: RuntimeNode | None, provider: str, seat_id: str | None) -> SeatRef:
    """节点 + AI + 席位 → 账号。`seat_id` 为空（旧节点的上报不带席位号）按当前席位算；
    节点没有上报席位清单时只有一个席位，也按当前席位算。清单里找不到的席位解析不出账号。"""
    cap = ((node.capabilities or {}).get(provider) or {}) if node is not None else {}
    seats = [s for s in (cap.get("seats") or []) if isinstance(s, dict)]
    current = next((s for s in seats if s.get("active")), None)
    if current is None:
        reported, seat, active = cap.get("account"), "default", True
    elif seat_id is None or seat_id == current.get("id"):
        reported, seat, active = current.get("account"), str(current.get("id") or ""), True
    else:
        found = next((s for s in seats if s.get("id") == seat_id), None)
        reported, seat, active = (found.get("account") if found is not None else ""), seat_id, False
    key = _norm(reported)
    if provider != "opencode":
        return SeatRef(key, active, key)
    if key and node is not None:
        key = f"{key}#{node.id}:{seat}".casefold()
    return SeatRef(key, active, str(reported or "").strip())
