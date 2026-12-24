"""自动切换用例的公共件：让节点在线、给节点配席位、加别的节点上的实例、写账号额度。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RelayServer, RuntimeAccount, RuntimeNode, Setting
from tests.fakes.runtime_node import add_node

NOW = datetime.now(UTC)
RESET_5H = NOW + timedelta(hours=3)
RESET_7D = NOW + timedelta(days=4)


def seat(seat_id: str, account: str, *, active: bool = False, login: str = "ready") -> dict:
    return {"id": seat_id, "label": seat_id, "account": account, "login": login, "active": active}


def backend(*seats: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """节点能力里一种 AI 的那一项：已安装、已登录、支持换席位；给了席位就带上席位清单。"""
    cap: dict[str, Any] = {"installed": True, "login": "ready", "seat_switch_v1": True, **extra}
    if seats:
        cap["seats"] = list(seats)
        cap["account"] = next((s["account"] for s in seats if s["active"]), "")
    return cap


async def bring_online(
    session: AsyncSession, node: RuntimeNode, capabilities: dict[str, Any] | None = None
) -> RuntimeNode:
    node.heartbeat_at = datetime.now(UTC)
    if capabilities is not None:
        node.capabilities = capabilities
    await session.flush()
    return node


async def other_relay(
    session: AsyncSession,
    name: str,
    provider: str = "claude",
    *,
    node: RuntimeNode | None = None,
    used: tuple[float, float] | None = (10, 5),
    capabilities: dict[str, Any] | None = None,
    **values: Any,
) -> RelayServer:
    """另一台在线节点（或给定节点）上的实例；`used` 是 5 小时、7 天两个窗口的用量，None 表示
    没有任何额度数据。节点一个月前就注册了：不是员工现在那台重新安装出来的。"""
    if node is None:
        node = await add_node(session, name=name, created_at=NOW - timedelta(days=30))
        await bring_online(session, node, capabilities or {provider: backend()})
    relay = RelayServer(
        runtime_node_id=node.id, name=f"{name}/{provider}", model_provider=provider, **values
    )
    if used is not None:
        relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = (
            Decimal(str(used[0])),
            Decimal(str(used[1])),
        )
        relay.rate_limit_5h_resets_at, relay.rate_limit_7d_resets_at = RESET_5H, RESET_7D
        relay.rate_limit_probed_at = datetime.now(UTC)
    session.add(relay)
    await session.flush()
    return relay


async def account_quota(
    session: AsyncSession,
    provider: str,
    account: str,
    *,
    used: tuple[float, float] | None = (10, 5),
    exhausted_until: datetime | None = None,
) -> RuntimeAccount:
    """账号额度行。`used` 为 None 时只有撞限记下的恢复时间，没有用量。"""
    row = RuntimeAccount(provider=provider, account=account, exhausted_until=exhausted_until)
    if used is not None:
        row.five_hour_used_pct, row.seven_day_used_pct = (
            Decimal(str(used[0])),
            Decimal(str(used[1])),
        )
        row.five_hour_resets_at, row.seven_day_resets_at = RESET_5H, RESET_7D
        row.observation = {"windows": {}}
        row.probed_at = datetime.now(UTC)
    session.add(row)
    await session.flush()
    return row


async def set_mode(session: AsyncSession, value: str) -> None:
    """全平台自动切换的档位（off / observe / on）。"""
    session.add(Setting(key="auto_switch_mode", value=value))
    await session.commit()


class SeatAgent:
    """假的节点席位操作：记下收到的操作，`seat-activate` 之后返回换好的席位清单。

    `fail` 给了就让换席位报这个错；`quota` 是 `seat-quota-probe` 返回的额度（None 表示读不到）。
    """

    def __init__(self, seats: list[dict[str, Any]], *, fail: Exception | None = None) -> None:
        self.seats = [dict(s) for s in seats]
        self.fail = fail
        self.quota: dict[str, Any] | None = None
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(
        self, relay: RelayServer, cipher: object, operation: str, payload: dict | None = None
    ) -> dict[str, Any]:
        self.calls.append((operation, dict(payload or {})))
        if operation == "seat-quota-probe":
            return {"success": True, "rate_limits": self.quota}
        if self.fail is not None:
            raise self.fail
        if operation == "seat-activate":
            for item in self.seats:
                item["active"] = item["id"] == (payload or {})["seat_id"]
        return {"success": True, "seats": self.seats}

    def operations(self) -> list[str]:
        return [name for name, _ in self.calls]


async def mirror_ready(session: AsyncSession, monkeypatch: Any, *relays: RelayServer, **agent: Any):  # type: ignore[no-untyped-def]
    """会话状态镜像开着，这些实例所在的节点都对 Claude 声明了能力，两两已知是同一份目录。
    节点由 `tests.integration.test_rebind.Nodes` 扮演（`agent` 是它的参数：`found` 是现场探测的
    回答，`current` / `available` 是对镜像的回答，`files` 是能搬出来的会话文件），返回它。"""
    from coreman.core.bots import workspace_transfer
    from coreman.core.relay import node_links
    from tests.integration.test_rebind import Nodes

    session.add(Setting(key="session_state_mirror", value="on"))
    nodes = []
    for relay in relays:
        node = await session.get(RuntimeNode, relay.runtime_node_id)
        assert node is not None
        claude = {**(node.capabilities.get("claude") or {}), "state_mirror_v1": True}
        node.capabilities = {**node.capabilities, "claude": claude}
        nodes.append(node)
    for other in nodes[1:]:
        await node_links.record(session, nodes[0].id, other.id, True, datetime.now(UTC))
    await session.commit()
    fake = Nodes(**agent)
    monkeypatch.setattr(workspace_transfer, "call_agent", fake)
    return fake
