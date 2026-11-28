"""运行时额度用完时自动换运行时：档位、候选方案与决定记录。

全平台档位（设置项 `auto_switch_mode`）：`off` 不做，`observe` 只算出会换到哪并记下来，`on` 才动手。
每位员工另有 `bots.auto_switch`：`on` / `seat_only` / `off`，个人助理固定按 `seat_only`。

`plan_switch` 只读库、不改任何东西：给一位员工排出现在可以换去的地方，按优先级从前到后。
限流切换卡片的推荐目标、只记录档位下的记录都用它。
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import runtime as assistant_runtime
from coreman.core.assistants.records import is_assistant
from coreman.core.bots.permissions import relay_allowed_for_bot
from coreman.core.bots.relay_policy import backend_unavailable_reason, relay_visible
from coreman.core.chat.rate_limit import _UNHEALTHY, allowed_providers
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, User
from coreman.core.relay import accounts, node_links
from coreman.core.relay.capacity import of_account
from coreman.core.relay.labels import load_nodes
from coreman.core.relay.models import default_model, effective_models, load_catalog
from coreman.core.runtime_nodes.transport import online
from coreman.core.settings_store import SettingsStore

MODE_KEY = "auto_switch_mode"
MODES = ("off", "observe", "on")
Setting = Literal["on", "seat_only", "off"]
# 同一层里的先后：可用 → 不知道（动手前先读一次额度）→ 紧张。
_RANK = {"ok": 0, "unknown": 1, "tight": 2}


async def mode(store: SettingsStore) -> str:
    """全平台档位；库里是认不出的值时按 observe（只记不动手）。"""
    value = await store.get(MODE_KEY, default="observe")
    return value if value in MODES else "observe"


def setting_of(bot: Bot) -> Setting:
    """这位员工自动切换的范围。个人助理换机不带目录内容，只跟着整机换席位。"""
    if is_assistant(bot):
        return "seat_only"
    return bot.auto_switch if bot.auto_switch in ("on", "seat_only", "off") else "on"  # type: ignore[return-value]


@dataclass(frozen=True)
class Candidate:
    """一个可以换去的地方。

    层（`tier`）：1 本机同一种 AI 的另一个席位；2 同底座、同一份工作目录的另一台；3 同底座、
    另一份存储；4 另一种底座、同一份工作目录（含本机的另一种 AI）；5 另一种底座、另一份存储。
    `kind` 为 `seat` 时 `relay_id` 是员工当前的实例、`seat_id` 是要换上的席位；为 `relay` 时
    `relay_id` 是目标实例。`account` 是给人看的账号。`capacity` 只会是 ok / tight / unknown：
    用完的不进候选；unknown 的 `needs_probe` 为真，动手前要先读一次额度。
    """

    tier: int
    kind: Literal["seat", "relay"]
    node_id: uuid.UUID
    node_name: str
    provider: str
    relay_id: uuid.UUID
    seat_id: str | None
    account: str
    capacity: str
    used: float | None
    lossy: bool
    needs_probe: bool
    bound: int = 0

    def as_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["node_id"], data["relay_id"] = str(self.node_id), str(self.relay_id)
        return data


def _order(c: Candidate) -> tuple[Any, ...]:
    # 没有数的（OpenCode）排在同档有数的后面；并列时取绑定员工少的，再按名字，结果稳定。
    return (
        c.tier,
        _RANK[c.capacity],
        c.used is None,
        c.used or 0.0,
        c.bound,
        c.node_name,
        c.seat_id or "",
    )


def _usable(node: RuntimeNode | None) -> bool:
    return bool(node is not None and node.is_active and not node.draining and online(node))


async def plan_switch(
    session: AsyncSession, bot: Bot, now: datetime, *, setting: Setting | None = None
) -> list[Candidate]:
    """这位员工现在可以换去哪，按优先级排好。只读，不取任何锁。

    员工设为不自动换、没绑运行时时为空；`seat_only`（含个人助理）只有第 1 层。换到别的实例的
    候选按员工创建人的身份过可见性与团队策略，和手动切换时的校验一致。`setting` 给了就不看
    员工自己的设置（限流切换卡片是人来点的，不受自动切换的范围限制）。
    """
    setting = setting or setting_of(bot)
    current = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    if setting == "off" or current is None or current.runtime_node_id is None:
        return []
    provider = current.model_provider
    here = await session.get(RuntimeNode, current.runtime_node_id, populate_existing=True)
    rows = await accounts.load_accounts(session)
    out: list[Candidate] = []
    cap = ((here.capabilities or {}).get(provider) or {}) if here is not None else {}
    if here is not None and _usable(here) and cap.get("seat_switch_v1") is True:
        for seat in cap.get("seats") or []:
            if not isinstance(seat, dict) or seat.get("active") or seat.get("login") != "ready":
                continue
            seat_id = str(seat.get("id") or "")
            ref = accounts.seat_ref(here, provider, seat_id)
            room = of_account(rows.get((provider, ref.account)), provider, now)
            if room.state == "exhausted":
                continue
            out.append(
                Candidate(
                    tier=1,
                    kind="seat",
                    node_id=here.id,
                    node_name=here.name,
                    provider=provider,
                    relay_id=current.id,
                    seat_id=seat_id,
                    account=ref.name,
                    capacity=room.state,
                    used=room.used,
                    lossy=False,
                    needs_probe=room.state == "unknown",
                )
            )
    creator = await session.get(User, bot.created_by)
    if setting != "on" or creator is None:
        return sorted(out, key=_order)
    relays = list(
        await session.scalars(
            select(RelayServer).where(
                RelayServer.is_active.is_(True),
                RelayServer.runtime_node_id.is_not(None),
                RelayServer.id != current.id,
            )
        )
    )
    nodes = await load_nodes(session, relays)
    shared = await node_links.shared_with(session, current.runtime_node_id)
    catalog = await load_catalog(session)
    bound: dict[uuid.UUID, int] = {
        relay_id: count
        for relay_id, count in await session.execute(
            select(Bot.relay_server_id, func.count())
            .where(Bot.relay_server_id.is_not(None))
            .group_by(Bot.relay_server_id)
        )
    }
    family = allowed_providers(provider)
    for relay in relays:
        node = nodes.get(relay.runtime_node_id)
        if (
            node is None
            or not _usable(node)
            or backend_unavailable_reason(relay, node) is not None
            or relay.health_status in _UNHEALTHY
            or not relay_visible(creator, relay)
            or not relay_allowed_for_bot(
                creator, relay, bot_team_id=bot.team_id, creator_team_id=creator.team_id
            )
        ):
            continue
        if (
            bot.model not in effective_models(relay, catalog)
            and default_model(relay.model_provider, catalog) is None
        ):
            continue
        ref = accounts.seat_ref(node, relay.model_provider, None)
        room = of_account(
            rows.get((relay.model_provider, ref.account)), relay.model_provider, now, relay=relay
        )
        if room.state == "exhausted":
            continue
        # 助理只能去助理池或所有者本人的私有运行时；普通员工不能进助理的节点。
        problem = (
            await assistant_runtime.switch_target_error(session, relay, node, bot.owner_id)
            if is_assistant(bot)
            else await assistant_runtime.standard_bind_error(session, relay, lock=False)
        )
        if problem is not None:
            continue
        same_backend = relay.model_provider in family
        same_directory = node.id == current.runtime_node_id or node.id in shared
        tier = (2 if same_directory else 3) if same_backend else (4 if same_directory else 5)
        out.append(
            Candidate(
                tier=tier,
                kind="relay",
                node_id=node.id,
                node_name=node.name,
                provider=relay.model_provider,
                relay_id=relay.id,
                seat_id=None,
                account=ref.name,
                capacity=room.state,
                used=room.used,
                lossy=not same_backend,
                needs_probe=room.state == "unknown",
                bound=bound.get(relay.id, 0),
            )
        )
    return sorted(out, key=_order)
