"""重新分配运行时：必须挪的员工按什么先后挑去处、没处可去时怎么说、换了 AI 的能不能换回来；谁不参与
分配（个人助理、现在不能动的员工）；保存时一位不成不连累别人。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import rebalance
from coreman.core.bus import tasks
from coreman.core.db.models import Bot, BotMember, ChatLog, RelayServer, RuntimeNode, Task, User
from coreman.core.db.session import make_session_factory
from coreman.core.relay.models import default_model, effective_models, load_catalog
from tests.integration.assistant_helpers import into_assistant
from tests.integration.auto_switch_helpers import account_quota, backend, other_relay, seat
from tests.integration.evacuate_helpers import crew, manager, switch_tasks

HOME = "node-1 / claude"


def log(bot: Bot, relay: RelayServer, tokens: float, *, hours_ago: float = 1) -> ChatLog:
    return ChatLog(
        bot_id=bot.id,
        bot_key=bot.bot_key,
        platform="wecom",
        relay_server_id=relay.id,
        chat_type="single",
        message_type="text",
        status="success",
        request_at=datetime.now(UTC) - timedelta(hours=hours_ago),
        input_tokens=int(tokens),
    )


async def placed(session: AsyncSession) -> dict[str, tuple[str, str]]:
    """方案里每位员工去哪、为什么。"""
    plan = await rebalance.plan(session, await manager(session), datetime.now(UTC))
    return {row.bot.name: (plan.names[row.to_relay.id], row.reason) for row in plan.rows}


class Account(NamedTuple):
    """别的节点上的一个账号：`used` 是 5 小时、7 天已用的百分比，`capacity` 是 7 天容量（Token），
    `window` 是一个 5 小时窗口有多大（Token；给了就要让 5 小时已用不低于 20%，否则估不出）。"""

    node: str
    provider: str
    used: tuple[float, float]
    capacity: int = 1000
    window: int | None = None


async def leave(session: AsyncSession, accounts: list[Account]) -> None:
    """node-1 / claude 的账号已经用完，上面的演示00 最近 7 天用了 300（分两天，各集中在一个小时
    里），必须挪走；`accounts` 是别的去处。

    各账号有多大由已停用的演示01 从前的用量估出来：它不参与分配，也不算进谁的预计用量。
    """
    (bot, past), claude, _ = await crew(session, 2)
    past.enabled = False
    await account_quota(session, "claude", "a@example.com", used=(10, 100))
    session.add_all([log(bot, claude, 150, hours_ago=ago) for ago in (26, 50)])
    for item in accounts:
        relay = await other_relay(session, item.node, item.provider, used=item.used)
        if item.provider == "opencode":
            continue
        recent = item.window * item.used[0] / 100 if item.window else 0
        session.add_all(
            [
                log(past, relay, recent),
                log(past, relay, item.capacity * item.used[1] / 100 - recent, hours_ago=30),
            ]
        )
    await session.commit()


@pytest.mark.parametrize(
    ("accounts", "goes_to"),
    [
        pytest.param(
            [Account("node-2", "claude", (5, 40)), Account("node-3", "codex", (5, 5))],
            "node-2 / claude",
            id="same_ai_has_room",
        ),
        pytest.param(
            # 那边最忙的 5 小时会超（一个窗口 50，他一个小时就用 150），7 天额度装得下就够。
            [Account("node-2", "claude", (20, 40), window=50), Account("node-3", "codex", (5, 5))],
            "node-2 / claude",
            id="same_ai_has_seven_day_room_only",
        ),
        pytest.param(
            # Antigravity 也还没满，但放他进去会到 97%：先去装得下的 Codex。
            [Account("node-2", "antigravity", (5, 80)), Account("node-3", "codex", (5, 10))],
            "node-3 / codex",
            id="other_metered_ai_that_fits",
        ),
        pytest.param(
            [
                Account("node-2", "antigravity", (20, 40), window=50),
                Account("node-3", "codex", (5, 5)),
            ],
            "node-2 / antigravity",
            id="preferred_ai_has_seven_day_room_only",
        ),
        pytest.param(
            [
                Account("node-2", "antigravity", (5, 92)),
                Account("node-3", "codex", (5, 92)),
                Account("node-4", "opencode", (5, 5)),
            ],
            "node-4 / opencode",
            id="unmetered_when_every_metered_account_is_full",
        ),
        pytest.param(
            # 都过了 90% 但没用完：总比留在用完的账号上强，给最优先的一种，不看谁更空。
            [Account("node-2", "codex", (5, 91)), Account("node-3", "antigravity", (5, 94))],
            "node-3 / antigravity",
            id="all_nearly_full_takes_the_preferred_ai",
        ),
        pytest.param(
            # 同一种 AI 里先避开 5 小时快用完的那个，哪怕它的 7 天额度更空。
            [Account("node-2", "claude", (95, 91)), Account("node-3", "claude", (5, 97))],
            "node-3 / claude",
            id="all_nearly_full_avoids_a_hot_five_hour_window",
        ),
        pytest.param(
            # 再避开过了 95% 预警线的那个，哪怕另一个账号小、放他进去会超得更多。
            [
                Account("node-2", "claude", (5, 96), capacity=4000),
                Account("node-3", "claude", (5, 91), capacity=600),
            ],
            "node-3 / claude",
            id="all_nearly_full_avoids_a_tight_account",
        ),
    ],
)
async def test_employee_of_a_used_up_account_takes_the_best_place_left(
    db_session: AsyncSession, accounts: list[Account], goes_to: str
) -> None:
    await leave(db_session, accounts)

    assert await placed(db_session) == {"演示00": (goes_to, "exhausted")}


def _down(relay: RelayServer, node: RuntimeNode) -> None:
    relay.health_status = "down"


def _signed_out(relay: RelayServer, node: RuntimeNode) -> None:
    node.capabilities = {**node.capabilities, "claude": {"installed": True, "login": "required"}}


def _draining(relay: RelayServer, node: RuntimeNode) -> None:
    node.draining = True


@pytest.mark.parametrize("broken", [_down, _signed_out, _draining])
async def test_employees_leave_an_instance_that_cannot_be_used(
    db_session: AsyncSession, broken: Callable[[RelayServer, RuntimeNode], None]
) -> None:
    """账号额度还很空，坏的是实例：另一台机器上的同一个账号照样能用。"""
    (bot,), claude, node = await crew(db_session, 1)
    broken(claude, node)
    await account_quota(db_session, "claude", "a@example.com", used=(5, 5))
    same = {"claude": backend(seat("default", "a@example.com", active=True))}
    await other_relay(db_session, "node-2", capabilities=same)
    db_session.add(log(bot, claude, 50))
    await db_session.commit()

    assert await placed(db_session) == {"演示00": ("node-2 / claude", "unavailable")}


async def test_a_nearly_full_place_is_better_than_an_instance_that_cannot_be_used(
    db_session: AsyncSession,
) -> None:
    """别处都过了 90% 但没用完：留在坏了的实例上他一直干不了活，照样挪。"""
    (bot,), claude, _ = await crew(db_session, 1)
    claude.health_status = "down"
    await account_quota(db_session, "claude", "a@example.com", used=(5, 5))
    await other_relay(db_session, "node-2", used=(5, 92))
    db_session.add(log(bot, claude, 50))
    await db_session.commit()

    assert await placed(db_session) == {"演示00": ("node-2 / claude", "unavailable")}


async def test_a_pinned_employee_gets_the_last_room_on_his_ai_first(
    db_session: AsyncSession,
) -> None:
    """同一种 AI 只剩一个人的位置：给固定了模型的（他去不了别的 AI），用得更多的那位去 Codex。"""
    bots, claude, _ = await crew(db_session, 3)
    heavy, pinned, past = bots
    pinned.model_pinned, past.enabled = True, False
    await account_quota(db_session, "claude", "a@example.com", used=(10, 100))
    same = await other_relay(db_session, "node-2", used=(5, 65))
    codex = await other_relay(db_session, "node-3", "codex", used=(5, 5))
    db_session.add_all(
        [
            log(heavy, claude, 300, hours_ago=30),
            log(pinned, claude, 250, hours_ago=30),
            # 两个账号各能装 1000。
            log(past, same, 650, hours_ago=30),
            log(past, codex, 50, hours_ago=30),
        ]
    )
    await db_session.commit()

    assert await placed(db_session) == {
        "演示00": ("node-3 / codex", "exhausted"),
        "演示01": ("node-2 / claude", "exhausted"),
    }


@pytest.mark.parametrize("used_up", [False, True])
async def test_nowhere_to_go_is_said_instead_of_looking_fine(
    db_session: AsyncSession, used_up: bool
) -> None:
    """实例坏了、或账号用完了，别处又没有能去的：留在原处，写明是没处可去。"""
    (bot,), claude, _ = await crew(db_session, 1)
    if not used_up:
        claude.health_status = "auth_fail"
    await account_quota(db_session, "claude", "a@example.com", used=(5, 100 if used_up else 5))
    db_session.add(log(bot, claude, 50))
    await db_session.commit()

    assert await placed(db_session) == {"演示00": (HOME, "nowhere")}


async def test_account_whose_window_has_just_reset_counts_as_empty(
    db_session: AsyncSession,
) -> None:
    """两个窗口一小时前都重置了，节点还没报新的读数：上个周期的 95% 不作数，不往外挪人。"""
    bots, claude, _ = await crew(db_session, 2)
    codex = await other_relay(db_session, "node-2", "codex", used=(5, 10))
    row = await account_quota(db_session, "claude", "a@example.com", used=(95, 95))
    row.five_hour_resets_at = row.seven_day_resets_at = datetime.now(UTC) - timedelta(hours=1)
    db_session.add_all([log(bots[0], claude, 300, hours_ago=30), log(bots[1], codex, 100)])
    await db_session.commit()

    plan = await rebalance.plan(db_session, await manager(db_session), datetime.now(UTC))

    assert {r.bot.name: (r.changed, r.reason) for r in plan.rows} == {
        "演示00": (False, "fits"),
        "演示01": (False, "fits"),
    }
    here = next(p for p in plan.as_json()["pools"] if p["provider"] == "claude")
    assert (here["used_7d"], here["resets_7d"]) == (0.0, None)
    assert (here["used_5h"], here["resets_5h"]) == (0.0, None)


@pytest.mark.parametrize("window", ["five_hour", "seven_day"])
async def test_each_window_goes_by_its_own_reset_time(
    db_session: AsyncSession, window: str
) -> None:
    """只有一个窗口重置了：只有它按 0 算，另一个的读数和重置时间照旧。"""
    (bot,), claude, _ = await crew(db_session, 1)
    row = await account_quota(db_session, "claude", "a@example.com", used=(40, 30))
    setattr(row, f"{window}_resets_at", datetime.now(UTC) - timedelta(hours=1))
    db_session.add(log(bot, claude, 300, hours_ago=30))
    await db_session.commit()

    plan = await rebalance.plan(db_session, await manager(db_session), datetime.now(UTC))

    (here,) = plan.as_json()["pools"]
    five, seven = (0.0, 30.0) if window == "five_hour" else (40.0, 0.0)
    assert (here["used_5h"], here["used_7d"]) == (five, seven)
    assert (here["resets_5h"] is None, here["resets_7d"] is None) == (
        window == "five_hour",
        window == "seven_day",
    )


@pytest.mark.parametrize(
    ("home", "other"),
    # 换去的 AI 比原来的优先还是靠后都一样：能不换 AI 就不换。
    [("claude", "codex"), ("codex", "antigravity")],
)
async def test_employee_sent_to_another_ai_comes_back_when_the_same_ai_frees_up(
    db_session: AsyncSession, home: str, other: str
) -> None:
    """同一种 AI 的两个账号（各 1000）都会超。先从 node-1 挪演示01，那时 node-2 还装不下它，只好
    换一种 AI；随后 node-2 自己也挪走了演示02，腾出的地方正好给演示01：不用换 AI。"""
    bots, seeded, node = await crew(db_session, 4)
    seeded.is_active = False
    one = await other_relay(db_session, "node-1", home, node=node, used=(5, 62))
    two = await other_relay(db_session, "node-2", home, used=(5, 60))
    await other_relay(db_session, "node-3", other, used=(5, 5))
    model = default_model(home, await load_catalog(db_session))
    assert model is not None
    for bot, relay in zip(bots, (one, one, two, two), strict=True):
        bot.relay_server_id, bot.model = relay.id, model
    db_session.add_all(
        [
            log(bots[0], one, 420),
            log(bots[1], one, 200),
            log(bots[2], two, 300),
            log(bots[3], two, 300),
        ]
    )
    await db_session.commit()

    assert await placed(db_session) == {
        "演示00": (f"node-1 / {home}", "fits"),
        "演示01": (f"node-2 / {home}", "over"),
        "演示02": (f"node-3 / {other}", "over"),
        "演示03": (f"node-2 / {home}", "fits"),
    }


async def changed_while_waiting(
    db_engine: AsyncEngine,
    bot_id: uuid.UUID,
    change: Callable[[Bot], None],
    call: Coroutine[Any, Any, Any],
) -> Any:
    """别人正锁着这位员工的那一行、改了还没提交；等 `call` 停在这把锁上再提交，返回它的结果。"""
    factory = make_session_factory(db_engine)
    async with asyncio.timeout(15), factory() as other, factory() as probe:
        bot = await other.get(Bot, bot_id, with_for_update=True)
        assert bot is not None
        change(bot)
        await other.flush()
        holder = await other.scalar(text("SELECT pg_backend_pid()"))
        running = asyncio.create_task(call)
        try:
            while not await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE CAST(:holder AS integer) = ANY(pg_blocking_pids(pid))"
                ),
                {"holder": holder},
            ):
                await probe.rollback()
                assert not running.done(), "没有等锁就结束了"
                await asyncio.sleep(0.01)
            await other.commit()
            return await running
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


async def test_assistants_only_count_and_never_show_up_in_the_plan(
    db_session: AsyncSession,
) -> None:
    """个人助理只有所有者看得到：方案里没有它的名字和用量，只有个数；用量照算在账号上。"""
    (bot, helper), claude, _ = await crew(db_session, 2)
    owner = await db_session.get(User, helper.created_by)
    assert owner is not None
    helper.platform, helper.name = "feishu", "某人的助理"
    await into_assistant(db_session, helper, owner)
    await account_quota(db_session, "claude", "a@example.com", used=(5, 50))
    db_session.add_all([log(bot, claude, 300), log(helper, claude, 200)])
    await db_session.commit()

    plan = await rebalance.plan(db_session, await manager(db_session), datetime.now(UTC))

    data = plan.as_json()
    assert [item["name"] for item in data["items"]] == ["演示00"] and data["assistants"] == 1
    shown = json.dumps(data, ensure_ascii=False, default=str)
    assert helper.name not in shown and helper.bot_key not in shown and str(helper.id) not in shown
    (pool,) = [p for p in data["pools"] if p["provider"] == "claude"]
    assert (pool["bots_before"], pool["bots_after"]) == (2, 2)
    # 容量 1000，两位合计 500：助理的用量照样占着这个账号。
    assert (pool["week_before"], pool["week_after"]) == (50.0, 50.0)


async def test_an_assistant_handed_in_directly_is_refused(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    (helper,), claude, _ = await crew(db_session, 1)
    owner = await db_session.get(User, helper.created_by)
    assert owner is not None
    helper.platform = "feishu"
    await into_assistant(db_session, helper, owner)
    target = await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    (result,) = await rebalance.queue(
        make_session_factory(db_engine),
        moves=[rebalance.Move(helper.id, claude.id, target.id, None)],
        actor_id=actor.id,
        ip=None,
    )

    assert (result.status, result.reason) == ("denied", "个人助理只有所有者本人能换运行时")
    assert await switch_tasks(db_session) == []


async def test_employees_that_cannot_be_moved_stay_with_the_reason(
    db_session: AsyncSession,
) -> None:
    """账号会超，挪走任何一位都够：目录正在迁移的、切换已在排队的、发起人没有权限的都不动，只挪
    演示03：他不是发起人建的，但发起人是他的管理员。"""
    bots, claude, _ = await crew(db_session, 4)
    busy, switching, foreign, free = bots
    codex = await other_relay(db_session, "node-2", "codex", used=(5, 5))
    await account_quota(db_session, "claude", "a@example.com", used=(5, 60))
    busy.workspace_state = "migrating"
    busy.workspace_deadline = datetime.now(UTC) + timedelta(minutes=30)
    await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=switching.id,
            kind="relay_switch",
            payload={"origin": "admin", "target_relay_server_id": str(codex.id)},
        ),
    )
    actor = await db_session.get(User, busy.created_by)
    assert actor is not None
    someone = User(login_name="amy", display_name="Amy")
    db_session.add(someone)
    await db_session.flush()
    foreign.created_by = free.created_by = someone.id
    db_session.add(BotMember(bot_id=free.id, user_id=actor.id))
    db_session.add_all([log(bot, claude, 250) for bot in bots])
    await db_session.commit()

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    rows = {item["name"]: item for item in plan.as_json()["items"]}
    assert {
        name: (row["movable"], row["to"]["runtime"], row["reason"]) for name, row in rows.items()
    } == {
        "演示00": (False, HOME, "not_ready"),
        "演示01": (False, HOME, "in_flight"),
        "演示02": (False, HOME, "no_permission"),
        "演示03": (True, "node-2 / codex", "over"),
    }
    assert all(row["weekly_tokens"] == 250 and row["messages"] == 1 for row in rows.values())
    # 留着的三位仍算在原来的账号上。
    pools = {p["provider"]: (p["bots_before"], p["bots_after"]) for p in plan.as_json()["pools"]}
    assert pools == {"claude": (4, 3), "codex": (0, 1)}


async def test_one_refused_or_failed_employee_does_not_stop_the_others(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bots, claude, _ = await crew(db_session, 3)
    fine = await other_relay(db_session, "node-2")
    closed = await other_relay(db_session, "node-3", is_active=False)
    actor = await manager(db_session)
    real = tasks.enqueue

    async def enqueue(session: AsyncSession, new: tasks.NewTask) -> Task | None:
        if new.bot_id == bots[1].id:
            raise DBAPIError("INSERT", {}, Exception("connection lost"))
        return await real(session, new)

    monkeypatch.setattr(tasks, "enqueue", enqueue)

    results = await rebalance.queue(
        make_session_factory(db_engine),
        moves=[
            rebalance.Move(bots[0].id, claude.id, closed.id, None),
            rebalance.Move(bots[1].id, claude.id, fine.id, None),
            # 算完方案之后被删掉的员工。
            rebalance.Move(uuid.uuid4(), claude.id, fine.id, None),
            rebalance.Move(bots[2].id, claude.id, fine.id, None),
        ],
        actor_id=actor.id,
        ip=None,
    )

    assert [(r.status, r.reason) for r in results] == [
        ("denied", "目标运行时未注册或不可用"),
        ("failed", "数据库繁忙，稍后再试"),
        ("skipped", "员工不存在"),
        ("queued", None),
    ]
    (job,) = await switch_tasks(db_session)
    assert (job.bot_id, job.id) == (bots[2].id, results[3].task_id)


async def test_a_model_the_target_does_not_offer_falls_back_to_its_default(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """页面上选的模型目标已经不提供了：照样换，模型留给切换时按目标的默认定；还提供的照用。"""
    bots, claude, _ = await crew(db_session, 2)
    codex = await other_relay(db_session, "node-2", "codex")
    actor = await manager(db_session)
    offered = effective_models(codex, await load_catalog(db_session))[-1]

    results = await rebalance.queue(
        make_session_factory(db_engine),
        moves=[
            rebalance.Move(bots[0].id, claude.id, codex.id, "codex/no-longer-offered"),
            rebalance.Move(bots[1].id, claude.id, codex.id, offered),
        ],
        actor_id=actor.id,
        ip=None,
    )

    assert [r.status for r in results] == ["queued", "queued"]
    assert [t.payload["model"] for t in await switch_tasks(db_session)] == [None, offered]


async def test_an_employee_switched_by_someone_else_at_that_moment_is_skipped(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """校验都过了、正等这位员工的锁，别人的切换先提交了：按方案再换一次会把他从新地方拽走。"""
    (bot,), claude, _ = await crew(db_session, 1)
    fine = await other_relay(db_session, "node-2")
    elsewhere = await other_relay(db_session, "node-3")
    actor = await manager(db_session)

    def moved(row: Bot) -> None:
        row.relay_server_id = elsewhere.id

    (result,) = await changed_while_waiting(
        db_engine,
        bot.id,
        moved,
        rebalance.queue(
            make_session_factory(db_engine),
            moves=[rebalance.Move(bot.id, claude.id, fine.id, None)],
            actor_id=actor.id,
            ip=None,
        ),
    )

    assert result.status == "skipped" and "请重新计算" in (result.reason or "")
    assert await switch_tasks(db_session) == []
    await db_session.refresh(bot)
    assert bot.relay_server_id == elsewhere.id
