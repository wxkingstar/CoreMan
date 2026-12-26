"""运行时额度用完时自动换运行时：档位、候选方案与决定记录。

全平台档位（设置项 `auto_switch_mode`）：`off` 不做，`observe` 只算出会换到哪并记下来，`on` 才动手。
每位员工另有 `bots.auto_switch`：`on` / `same_model` / `seat_only` / `off`，
个人助理固定按 `seat_only`。
`same_model` 只换到还能用员工当前这个模型的地方（同节点别的席位，或同一种 AI、提供这个模型的实例），
给评审员这类必须用指定模型的员工。

`plan_switch` 只读库、不改任何东西：给一位员工排出现在可以换去的地方，按优先级从前到后。
限流切换卡片的推荐目标、只记录档位下的记录都用它。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import runtime as assistant_runtime
from coreman.core.assistants.records import inactive_assistant, is_assistant
from coreman.core.bots import rebind, stale_copies
from coreman.core.bots.permissions import relay_allowed_for_bot
from coreman.core.bots.relay_policy import (
    backend_unavailable_reason,
    member_can_use,
    relay_visible,
)
from coreman.core.bots.workspace_transfer import planned_path
from coreman.core.chat.rate_limit import _UNHEALTHY, allowed_providers
from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, RuntimeNode, User
from coreman.core.relay import accounts, node_links
from coreman.core.relay.capacity import of_account
from coreman.core.relay.custom_providers import is_ext_model, load_bindings
from coreman.core.relay.labels import load_nodes
from coreman.core.relay.models import effective_models, load_catalog, relay_default_model
from coreman.core.runtime_nodes import state_mirror
from coreman.core.runtime_nodes.transport import online
from coreman.core.settings_store import SettingsStore

MODE_KEY = "auto_switch_mode"
MODES = ("off", "observe", "on")
Setting = Literal["on", "same_model", "seat_only", "off"]
# 同一层里的先后：可用 → 不知道（动手前先读一次额度）→ 紧张；用完的只在算恢复时间时才列出。
_RANK = {"ok": 0, "unknown": 1, "tight": 2, "exhausted": 3}
# 只记录时：同一位员工在同一个账号上撞限，这么久之内只记一条。
OBSERVE_EVERY = timedelta(minutes=10)
# 记录里保留方案的前几项。
PLAN_KEPT = 20
# 不自动换席位的 AI：Antigravity 换席位是对调正在跑的对话也在用的令牌文件，跑着的 agy 会不会
# 把刷新的令牌写回去还没实测，自动切换偏偏在有对话时发生；它的员工只换到别的实例。
NO_AUTO_SEAT_PROVIDERS = frozenset({"antigravity"})
# 管理员迁出一台节点上的全部员工（见 core/bots/evacuate.py）：切换作业载荷里的 origin，
# 以及记录里的 trigger。
EVACUATE_ORIGIN = "evacuate"
EVACUATE_TRIGGER = "manual_evacuate"
# 调度员替人排的切换（见 core/work_tasks/runtime_switch.py）：作业载荷里的 origin，以及记录里的
# trigger。
DISPATCHER_ORIGIN = "dispatcher"
DISPATCHER_TRIGGER = "dispatcher_request"
# 管理员暂停了员工所在实例的当前席位（见 api/routers/runtime_seats.py）：当场给上面的员工各走一次
# 自动切换，记录里的 trigger。
SEAT_PAUSED_TRIGGER = "seat_paused"
# 员工所在的节点断了，有任务在等它（见 core/work_tasks/failover.py）：换到有他现成工作目录的
# 地方接着做，记录里的 trigger。
NODE_OFFLINE_TRIGGER = "node_offline"


async def mode(store: SettingsStore) -> str:
    """全平台档位；库里是认不出的值时按 observe（只记不动手）。"""
    value = await store.get(MODE_KEY, default="observe")
    return value if value in MODES else "observe"


def setting_of(bot: Bot) -> Setting:
    """这位员工自动切换的范围。个人助理换机不带目录内容，只跟着整机换席位。固定了模型的员工
    （`model_pinned`）设成 `on` 时按 `same_model` 算：不换到另一种 AI。"""
    if is_assistant(bot):
        return "seat_only"
    value = bot.auto_switch if bot.auto_switch in ("on", "same_model", "seat_only", "off") else "on"
    if value == "on" and bot.model_pinned:
        return "same_model"
    return value  # type: ignore[return-value]


def broad(bot: Bot) -> Setting:
    """人发起的切换（调度员代换、迁出节点、限流卡片、重新分配）排候选用的范围：不看员工自己的
    自动切换设置，但固定了模型的员工只换到提供当前模型的同一种 AI。"""
    return "same_model" if bot.model_pinned else "on"


@dataclass(frozen=True)
class Candidate:
    """一个可以换去的地方。

    层（`tier`）：1 本机同一种 AI 的另一个席位；2 同底座、同一份工作目录的另一台；3 同底座、
    另一份存储；4 另一种底座、同一份工作目录（含本机的另一种 AI）；5 另一种底座、另一份存储。
    `kind` 为 `seat` 时 `relay_id` 是员工当前的实例、`seat_id` 是要换上的席位；为 `relay` 时
    `relay_id` 是目标实例。`account` 是给人看的账号。`capacity` 通常只会是 ok / tight / unknown：
    用完的不进候选（`plan_switch(exhausted=True)` 时才列出，`until` 是它预计恢复的时间）；暂停了服务
    的席位、当前席位暂停了服务的实例都不进候选；
    unknown 的 `needs_probe` 为真，动手前要先读一次额度。`rebind` 为真表示排方案时看，换过去
    只用改绑定（见 core/bots/rebind.py）：只是提示，不影响排序，动手前还要现场确认。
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
    until: datetime | None = None
    rebind: bool = False

    def as_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["node_id"], data["relay_id"] = str(self.node_id), str(self.relay_id)
        data["until"] = self.until.isoformat() if self.until else None
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Candidate:
        """`as_json` 的逆运算：切换作业的载荷里带着选中的候选。别的版本写的载荷可能少了或多了
        字段：少了的用默认值，不认识的不要。"""
        until = data.get("until")
        known = {f.name for f in fields(cls)}
        return cls(
            **{
                **{k: v for k, v in data.items() if k in known},
                "node_id": uuid.UUID(str(data["node_id"])),
                "relay_id": uuid.UUID(str(data["relay_id"])),
                "until": datetime.fromisoformat(until) if until else None,
            }
        )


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


def spread(plan: Sequence[Candidate], incoming: Mapping[uuid.UUID, int]) -> list[Candidate]:
    """动手前重排：同一层、同一档余量里，别的员工刚被换去或正要换去的实例往后排。

    `incoming` 是各实例上这样的员工数。一个账号用完时它上面的员工会同时来挑，绑定数要等切换
    做完才变：不这样排，所有人都会挑中同一台。其余顺序不变（排序是稳定的）；换席位的候选
    整台节点一起换，不参与。
    """
    return sorted(
        plan,
        key=lambda c: (
            c.tier,
            _RANK[c.capacity],
            incoming.get(c.relay_id, 0) if c.kind == "relay" else 0,
        ),
    )


# 没有额度数据的账号（OpenCode）按用了这么多算：排在用得少的后面、用得多的前面。
UNKNOWN_USED = 50.0


def spread_by_load(
    plan: Sequence[Candidate], reserved: Mapping[uuid.UUID, float]
) -> list[Candidate]:
    """额度用完时动手前重排：同一层、同一档余量里，按「账号已用 + 已经预留给别的员工的」从低到高。

    `reserved` 是各实例所在的账号上，别的员工刚被换去或正要换去而预留的额度（百分点，见
    core/bots/switch_weight.py）。与 `spread` 的区别：`spread` 只数人数，人数不同时就不再看
    账号已经用了多少，会把人分到快用完的账号上；用得多的员工和用得少的员工也算一样。其余顺序
    不变（排序是稳定的）；换席位的候选整台节点一起换，不加预留。
    """
    return sorted(
        plan,
        key=lambda c: (
            c.tier,
            _RANK[c.capacity],
            (c.used if c.used is not None else UNKNOWN_USED)
            + (reserved.get(c.relay_id, 0.0) if c.kind == "relay" else 0.0),
        ),
    )


def usable(node: RuntimeNode | None) -> bool:
    """这台节点能不能换去：启用、没在下线、在线。自动切换作业开始时也按它复查目标。"""
    return bool(node is not None and node.is_active and not node.draining and online(node))


def plannable(bot: Bot) -> bool:
    """这位员工现在能不能排切换计划：已停用、个人助理不在可用状态、工作目录不是 ready、
    没绑运行时的，都不排。"""
    return bool(
        bot.enabled
        and not inactive_assistant(bot)
        and bot.workspace_state == "ready"
        and bot.relay_server_id is not None
    )


async def plan_switch(
    session: AsyncSession,
    bot: Bot,
    now: datetime,
    *,
    setting: Setting | None = None,
    actor: User | None = None,
    exhausted: bool = False,
    same_account: bool = False,
    copying: bool = True,
) -> list[Candidate]:
    """这位员工现在可以换去哪，按优先级排好。只读，不取任何锁。

    员工设为不自动换、没绑运行时时为空；员工已停用、个人助理不在可用状态、工作目录不是 ready
    （正在换机、初始化或忙）时也为空，已经在进行的切换不会被排到前面去。创建人账号停用或已删除
    时只剩第 1 层（可见性与团队策略按创建人的身份算，停用的人不再能授权别的实例）。
    不会换回员工当前正在用的账号：同一种 AI 上账号相同的席位和实例都不进候选，不论账号
    有没有记过用完。`seat_only`（含个人助理）只有第 1 层；`same_model` 另加同一种 AI、
    提供员工当前模型的实例（不退回实例的默认模型）。`setting` 给了就不看
    员工自己的设置（限流切换卡片是人来点的，不受自动切换的范围限制）。
    换到别的实例的候选要过可见性与团队策略：`actor` 给了就按这个人的身份过，和手动切换时的
    校验一致（限流切换卡片是给触发它的人的，点的时候也按点的人校验），创建人停用或已删除时
    也不再只剩席位。不给（无人值守）就按员工创建人的身份过，而且创建人一律按普通成员算
    （`member_can_use`）：没有人在场确认，管理者身份带来的「仅管理员可见」和别的团队的实例
    都不去。`exhausted=True` 时账号已用完的也列出来（排在各层最后，带预计恢复时间），用来算
    「都没余量时等到什么时候」。`same_account=True`（迁出节点时）别的实例上与当前账号相同的
    也列出来：那时换机不是因为账号用完，另一台机器上的同一个账号照样能用。
    `copying=False`：这次换过去不复制文件（节点断线时用目标上现成的目录）。要复制的不去会盖掉他
    没带走的目录的地方（见 stale_copies.uncopied）。
    """
    if not plannable(bot):
        return []
    setting = setting or setting_of(bot)
    current = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    if setting == "off" or current is None or current.runtime_node_id is None:
        return []
    provider = current.model_provider
    here = await session.get(RuntimeNode, current.runtime_node_id, populate_existing=True)
    rows = await accounts.load_accounts(session)
    out: list[Candidate] = []
    current_account = accounts.seat_ref(here, provider, None).account
    cap = ((here.capabilities or {}).get(provider) or {}) if here is not None else {}
    if (
        here is not None
        and usable(here)
        and cap.get("seat_switch_v1") is True
        and provider not in NO_AUTO_SEAT_PROVIDERS
    ):
        for seat in cap.get("seats") or []:
            if not isinstance(seat, dict) or seat.get("active") or seat.get("login") != "ready":
                continue
            seat_id = str(seat.get("id") or "")
            if accounts.seat_paused(current, here, seat_id):
                continue
            ref = accounts.seat_ref(here, provider, seat_id)
            room = of_account(rows.get((provider, ref.account)), provider, now)
            if current_account and ref.account == current_account:
                continue
            if room.state == "exhausted" and not exhausted:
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
                    until=room.until,
                )
            )
    creator = await session.get(User, bot.created_by)
    if actor is None and (creator is None or creator.status != "active"):
        return sorted(out, key=_order)
    if setting not in ("on", "same_model"):
        return sorted(out, key=_order)
    who = actor or creator
    assert who is not None
    creator_team_id = creator.team_id if creator else None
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
    left = await stale_copies.uncopied(session, bot) if copying else []
    catalog = await load_catalog(session)
    relay_bindings = await load_bindings(session, {relay.id for relay in relays})
    bot_uses_external = is_ext_model(bot.model)
    bound: dict[uuid.UUID, int] = {
        relay_id: count
        for relay_id, count in await session.execute(
            select(Bot.relay_server_id, func.count())
            .where(Bot.relay_server_id.is_not(None))
            .group_by(Bot.relay_server_id)
        )
    }
    family = allowed_providers(provider)
    # 会话状态镜像开着时，另一台节点上同一份目录、同一种 AI 的候选标成「只改绑定」（见
    # Candidate.rebind）。开关只在遇到第一个这样的候选时读一次。
    mirroring: bool | None = None
    for relay in relays:
        node = nodes.get(relay.runtime_node_id)
        bindings = relay_bindings.get(relay.id, [])
        if (
            node is None
            or not usable(node)
            or backend_unavailable_reason(relay, node, bindings) is not None
            or relay.health_status in _UNHEALTHY
        ):
            continue
        if left and stale_copies.covering(left, node.id, await planned_path(session, bot, relay)):
            continue
        if actor is None:
            # 无人值守：创建人按普通成员算，管理者身份不带来额外的去处。
            permitted = member_can_use(
                who, relay, bot_team_id=bot.team_id, creator_team_id=creator_team_id
            )
        else:
            permitted = relay_visible(who, relay) and relay_allowed_for_bot(
                who, relay, bot_team_id=bot.team_id, creator_team_id=creator_team_id
            )
        if not permitted:
            continue
        models = effective_models(relay, catalog, bindings, node=node)
        if bot_uses_external:
            # 外部模型只在目标实例也放行同一个外部模型时才算候选；不退回订阅默认模型。
            if bot.model not in models:
                continue
        elif setting == "same_model":
            if relay.model_provider not in family or bot.model not in models:
                continue
        else:
            # 订阅模型限流自动切换不得切到外部付费实例：只认订阅默认模型，不拿 ext/ 兜底。
            sub_default = relay_default_model(
                relay, catalog, bindings, node=node, include_external=False
            )
            if bot.model not in models and sub_default is None:
                continue
        ref = accounts.seat_ref(node, relay.model_provider, None)
        room = of_account(
            rows.get((relay.model_provider, ref.account)), relay.model_provider, now, relay=relay
        )
        if room.state == "exhausted" and not exhausted:
            continue
        if (
            not same_account
            and current_account
            and relay.model_provider == provider
            and ref.account == current_account
        ):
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
        rebind_only = same_directory and rebind.matches(bot, current, here, relay, node)
        if rebind_only and mirroring is None:
            mirroring = await state_mirror.enabled(session)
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
                until=room.until,
                rebind=bool(rebind_only and mirroring),
            )
        )
    return sorted(out, key=_order)


async def card_target(
    session: AsyncSession, bot: Bot, user: User, now: datetime
) -> RelayServer | None:
    """限流切换卡片推荐的目标：方案里第一个同底座、换到别的实例的候选。

    卡片是给触发它的人的：可见性与团队策略按他的身份算（点卡片时也按他校验）；余量不知道的
    不推荐（「不知道空不空」不是「空」）。没有合适的返回 None，不发卡片。
    """
    eligible = [
        c
        for c in await plan_switch(session, bot, now, setting=broad(bot), actor=user)
        if c.kind == "relay" and not c.lossy and not c.needs_probe
    ]
    # 文案说的是「换到余量更多的运行时」：有余量的排在前面，只剩紧张的才推荐紧张的。
    pick = next((c for c in eligible if c.capacity == "ok"), eligible[0] if eligible else None)
    return await session.get(RelayServer, pick.relay_id) if pick else None


@dataclass(frozen=True)
class Origin:
    """额度用完的那一头：员工所在的实例、跑那一轮的席位、席位登录的账号（给人看的）。"""

    relay_id: uuid.UUID
    seat_id: str
    account: str


async def origin_of(session: AsyncSession, relay: RelayServer, seat_id: str | None) -> Origin:
    """`seat_id` 为空（旧驱动不报席位）按节点的当前席位算。"""
    node = (
        await session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
        if relay.runtime_node_id
        else None
    )
    seat = seat_id or accounts.active_seat(node, relay.model_provider)
    return Origin(relay.id, seat, accounts.seat_ref(node, relay.model_provider, seat).name)


async def record(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    trigger: str,
    mode: str,
    origin: Origin | None,
    outcome: str,
    now: datetime,
    chosen: Candidate | None = None,
    plan: Sequence[Candidate] = (),
    duration_ms: int | None = None,
    error: str | None = None,
    resume_at: datetime | None = None,
    detail: dict[str, Any] | None = None,
) -> AutoSwitchEvent:
    """写一条自动切换记录。提交由调用方做。"""
    row = AutoSwitchEvent(
        created_at=now,
        bot_id=bot_id,
        trigger=trigger,
        mode=mode,
        from_relay_id=origin.relay_id if origin else None,
        from_seat_id=origin.seat_id if origin else None,
        from_account=origin.account if origin else None,
        tier=chosen.tier if chosen else None,
        kind=chosen.kind if chosen else None,
        target_relay_id=chosen.relay_id if chosen else None,
        target_seat_id=chosen.seat_id if chosen else None,
        target_account=chosen.account if chosen else None,
        outcome=outcome,
        lossy=bool(chosen and chosen.lossy),
        duration_ms=duration_ms,
        detail={
            **(detail or {}),
            "plan": [c.as_json() for c in plan[:PLAN_KEPT]],
            "candidates": len(plan),
        },
        error=error[:2000] if error else None,
        resume_at=resume_at,
    )
    session.add(row)
    await session.flush()
    return row


async def observe(
    session: AsyncSession,
    bot: Bot,
    *,
    relay_id: uuid.UUID,
    seat_id: str | None,
    trigger: str,
    mode: str,
    now: datetime,
) -> AutoSwitchEvent | None:
    """只记录：这位员工的一轮撞了限，记下此刻会把它换到哪（方案的第一项），什么都不动。

    员工设为不自动换、或现在排不了计划（见 `plannable`）的不记：那样的空计划会被读成
    「哪儿都去不了」。同一位员工在同一个账号上，`OBSERVE_EVERY` 之内只记一条：一个账号
    用完后它的每一轮都会撞限。
    """
    if setting_of(bot) == "off" or not plannable(bot):
        return None
    relay = await session.get(RelayServer, relay_id)
    if relay is None:
        return None
    origin = await origin_of(session, relay, seat_id)
    seen = await session.scalar(
        select(AutoSwitchEvent.id)
        .where(
            AutoSwitchEvent.bot_id == bot.id,
            AutoSwitchEvent.trigger == trigger,
            AutoSwitchEvent.outcome == "observed",
            AutoSwitchEvent.created_at > now - OBSERVE_EVERY,
            AutoSwitchEvent.from_relay_id == origin.relay_id,
            AutoSwitchEvent.from_seat_id == origin.seat_id,
            AutoSwitchEvent.from_account == origin.account,
        )
        .limit(1)
    )
    if seen is not None:
        return None
    plan = await plan_switch(session, bot, now)
    return await record(
        session,
        bot_id=bot.id,
        trigger=trigger,
        mode=mode,
        origin=origin,
        outcome="observed",
        now=now,
        chosen=plan[0] if plan else None,
        plan=plan,
        detail={"setting": setting_of(bot)},
    )
