"""重新分配运行时：按账号剩余额度与员工用量算方案、固定模型、把选中的员工排成切换作业。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch, rebalance
from coreman.core.db.models import Bot, ChatLog, RelayServer, RuntimeAccountReading
from coreman.core.db.session import make_session_factory
from tests.integration.auto_switch_helpers import RESET_5H, RESET_7D, account_quota, other_relay
from tests.integration.evacuate_helpers import crew, manager, switch_tasks


def _log(bot: Bot, relay: RelayServer, tokens: int, *, hours_ago: float = 1) -> ChatLog:
    return ChatLog(
        bot_id=bot.id,
        bot_key=bot.bot_key,
        platform="wecom",
        relay_server_id=relay.id,
        chat_type="single",
        message_type="text",
        status="success",
        request_at=datetime.now(UTC) - timedelta(hours=hours_ago),
        input_tokens=tokens,
    )


def brief(plan: rebalance.Plan) -> dict[str, tuple[str, str, str]]:
    names = plan.names
    return {
        row.bot.name: (names[row.from_relay.id], names[row.to_relay.id], row.reason)
        for row in plan.rows
    }


async def _setup(session: AsyncSession) -> tuple[list[Bot], RelayServer, RelayServer]:
    """node-1 / claude 上三位员工，账号 7 天已用 60%，窗口里用了 900 Token（容量估成 1500）；
    node-2 / codex 空着，7 天已用 5%（容量借 Claude 的估值）。"""
    bots, claude, _ = await crew(session, 3)
    codex = await other_relay(session, "node-2", "codex", used=(5, 5))
    await account_quota(session, "claude", "a@example.com", used=(10, 60))
    session.add_all([_log(bots[0], claude, 600), _log(bots[1], claude, 300)])
    await session.commit()
    return bots, claude, codex


async def test_over_full_account_sheds_the_smallest_employee_that_is_enough(
    db_session: AsyncSession,
) -> None:
    await _setup(db_session)
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    # 三位都留下会用到约 94%（超过 90%）：挪走一位就够，挑够的里面用量最小的；用量最大的不动。
    assert brief(plan) == {
        "演示00": ("node-1 / claude", "node-1 / claude", "fits"),
        "演示01": ("node-1 / claude", "node-2 / codex", "over"),
        "演示02": ("node-1 / claude", "node-1 / claude", "idle"),
    }
    data = plan.as_json()
    moved = next(i for i in data["items"] if i["name"] == "演示01")
    assert moved["changed"] and moved["lossy"] and moved["to"]["provider"] == "codex"
    assert moved["to"]["model"] and moved["to"]["model"] != moved["from"]["model"]
    # 要换的排在前面。
    assert data["items"][0]["name"] == "演示01"
    claude_pool = next(p for p in data["pools"] if p["provider"] == "claude")
    assert claude_pool["capacity_source"] == "measured" and claude_pool["capacity_tokens"] == 1500
    assert claude_pool["projected_before"] > 90 > claude_pool["projected_after"]
    # 整周负载：三位最近 7 天共 900，占容量 60%；挪走 300 的那位后 40%。
    assert (claude_pool["week_before"], claude_pool["week_after"]) == (60.0, 40.0)
    assert (claude_pool["bots_before"], claude_pool["bots_after"]) == (3, 2)
    codex_pool = next(p for p in data["pools"] if p["provider"] == "codex")
    assert codex_pool["capacity_source"] == "global"


async def test_pinned_model_never_crosses_to_another_ai(db_session: AsyncSession) -> None:
    bots, _, _ = await _setup(db_session)
    bots[1].model_pinned = True
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    # 固定了模型的别处没有它的模型，留在原处；只好挪下一位。
    assert brief(plan) == {
        "演示00": ("node-1 / claude", "node-2 / codex", "over"),
        "演示01": ("node-1 / claude", "node-1 / claude", "fits"),
        "演示02": ("node-1 / claude", "node-1 / claude", "idle"),
    }
    # 自动切换也按「只换同模型」算。
    assert auto_switch.setting_of(bots[1]) == "same_model"
    assert auto_switch.broad(bots[1]) == "same_model" and auto_switch.broad(bots[0]) == "on"

    # 都固定了：谁也挪不出去，账号会超也只能留在原处。
    bots[0].model_pinned = True
    await db_session.commit()
    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))
    assert brief(plan) == {
        "演示00": ("node-1 / claude", "node-1 / claude", "no_better"),
        "演示01": ("node-1 / claude", "node-1 / claude", "no_better"),
        "演示02": ("node-1 / claude", "node-1 / claude", "idle"),
    }


async def test_shed_employee_stays_on_the_same_ai_when_it_has_room(
    db_session: AsyncSession,
) -> None:
    """node-2 / codex 上两位员工会超；Claude 和另一个 Codex 账号都装得下挪出来的那位。"""
    bots, _, _ = await crew(db_session, 2)
    full = await other_relay(db_session, "node-2", "codex", used=(5, 60))
    await other_relay(db_session, "node-4", "codex", used=(5, 5))
    await account_quota(db_session, "claude", "a@example.com", used=(10, 75))
    for bot in bots:
        bot.relay_server_id = full.id
    db_session.add_all([_log(bots[0], full, 600), _log(bots[1], full, 300)])
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    assert brief(plan) == {
        "演示00": ("node-2 / codex", "node-2 / codex", "fits"),
        "演示01": ("node-2 / codex", "node-4 / codex", "over"),
    }


async def test_shed_employee_returns_home_once_others_leave(db_session: AsyncSession) -> None:
    """node-2 / codex 会超：挪走一位就够的只有用量最大的演示00，先挪到另一个 Codex 账号。之后
    两位小的被 Claude 接走（Claude 装得下它们俩，装不下演示00），原处又装得下了：演示00 不动。"""
    bots, _, _ = await crew(db_session, 3)
    full = await other_relay(db_session, "node-2", "codex", used=(5, 65))
    await other_relay(db_session, "node-4", "codex", used=(5, 5))
    await account_quota(db_session, "claude", "a@example.com", used=(10, 50))
    for bot in bots:
        bot.relay_server_id = full.id
    db_session.add_all(
        [_log(bots[0], full, 2200), _log(bots[1], full, 900), _log(bots[2], full, 900)]
    )
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    assert brief(plan) == {
        "演示00": ("node-2 / codex", "node-2 / codex", "fits"),
        "演示01": ("node-2 / codex", "node-1 / claude", "priority"),
        "演示02": ("node-2 / codex", "node-1 / claude", "priority"),
    }


async def test_busy_employee_on_a_lower_priority_ai_moves_to_claude(
    db_session: AsyncSession,
) -> None:
    bots, claude, _ = await crew(db_session, 2)
    codex = await other_relay(db_session, "node-2", "codex", used=(5, 40))
    await account_quota(db_session, "claude", "a@example.com", used=(5, 20))
    bots[1].relay_server_id = codex.id
    db_session.add_all([_log(bots[0], claude, 200), _log(bots[1], codex, 100)])
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    assert brief(plan)["演示01"] == ("node-2 / codex", "node-1 / claude", "priority")
    assert brief(plan)["演示00"] == ("node-1 / claude", "node-1 / claude", "fits")


async def test_preferred_ai_fills_only_to_the_lower_line_and_skips_light_users(
    db_session: AsyncSession,
) -> None:
    """Claude（容量 1000，已用 20%）对两位 Codex 上的员工都还没到 90%，但换过去只是换 AI、不是
    腾地方：用量大的那位装进去会到 71%（整周 90%），过了 70% 的线；用量小的那位不到全部员工合计
    的 1%。两位都不动。"""
    bots, claude, _ = await crew(db_session, 3)
    codex = await other_relay(db_session, "node-2", "codex", used=(5, 40))
    await account_quota(db_session, "claude", "a@example.com", used=(5, 20))
    bots[1].relay_server_id = bots[2].relay_server_id = codex.id
    db_session.add_all(
        [_log(bots[0], claude, 200), _log(bots[1], codex, 700), _log(bots[2], codex, 5)]
    )
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    assert plan.as_json()["fill_pct"] == rebalance.FILL_PCT == 70
    assert brief(plan) == {
        "演示00": ("node-1 / claude", "node-1 / claude", "fits"),
        "演示01": ("node-2 / codex", "node-2 / codex", "fits"),
        "演示02": ("node-2 / codex", "node-2 / codex", "fits"),
    }


async def test_account_that_lasts_until_reset_still_sheds_on_a_full_week_of_usage(
    db_session: AsyncSession,
) -> None:
    """Claude 账号 3 天前重置，这个窗口里用了 300 Token、30%（容量估成 1000）。两位员工最近 7 天
    共用了 1000（大半在重置之前）：到这次重置前只会到 87%，但重置之后一个完整周期要用满 100%。"""
    bots, claude, _ = await crew(db_session, 2)
    await other_relay(db_session, "node-2", "codex", used=(5, 5))
    await account_quota(db_session, "claude", "a@example.com", used=(10, 30))
    db_session.add_all(
        [
            _log(bots[0], claude, 200),
            _log(bots[0], claude, 400, hours_ago=120),
            _log(bots[1], claude, 100),
            _log(bots[1], claude, 300, hours_ago=120),
        ]
    )
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    # 挪走一位就够，挑够的里面用量小的；留下的那位整周 60%。
    assert brief(plan) == {
        "演示00": ("node-1 / claude", "node-1 / claude", "fits"),
        "演示01": ("node-1 / claude", "node-2 / codex", "over_week"),
    }
    claude_pool = next(p for p in plan.as_json()["pools"] if p["provider"] == "claude")
    assert claude_pool["capacity_tokens"] == 1000
    assert claude_pool["projected_before"] < 90
    assert (claude_pool["week_before"], claude_pool["week_after"]) == (100.0, 60.0)


async def test_queue_creates_admin_switch_jobs_and_skips_moved_employees(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bots, claude, codex = await _setup(db_session)
    actor = await manager(db_session)
    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))
    row = next(r for r in plan.rows if r.changed)

    results = await rebalance.queue(
        make_session_factory(db_engine),
        moves=[
            rebalance.Move(row.bot.id, claude.id, codex.id, row.model_to),
            # 方案算完后被换过了的员工：跳过。
            rebalance.Move(bots[1].id, codex.id, claude.id, None),
        ],
        actor_id=actor.id,
        ip="192.0.2.10",
    )

    assert [r.status for r in results] == ["queued", "skipped"]
    (task,) = await switch_tasks(db_session)
    assert task.bot_id == row.bot.id and task.id == results[0].task_id
    assert task.payload["origin"] == "admin"
    assert task.payload["target_relay_server_id"] == str(codex.id)
    assert task.payload["model"] == row.model_to

    # 已经排着一个切换的员工不再排第二个。
    again = await rebalance.queue(
        make_session_factory(db_engine),
        moves=[rebalance.Move(row.bot.id, claude.id, codex.id, row.model_to)],
        actor_id=actor.id,
        ip=None,
    )
    assert [r.status for r in again] == ["skipped"]


async def test_queue_refuses_to_cross_ai_for_a_pinned_employee(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bots, claude, codex = await _setup(db_session)
    bots[0].model_pinned = True
    await db_session.commit()
    actor = await manager(db_session)

    (result,) = await rebalance.queue(
        make_session_factory(db_engine),
        moves=[rebalance.Move(bots[0].id, claude.id, codex.id, None)],
        actor_id=actor.id,
        ip=None,
    )

    assert result.status == "denied" and "固定了模型" in (result.reason or "")
    assert await switch_tasks(db_session) == []


def _reading(
    five: float, seven: float, minutes_ago: int, *, resets_5h=RESET_5H
) -> RuntimeAccountReading:
    return RuntimeAccountReading(
        provider="claude",
        account="a@example.com",
        observed_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        five_hour_used_pct=five,
        five_hour_resets_at=resets_5h,
        seven_day_used_pct=seven,
        seven_day_resets_at=RESET_7D,
    )


def test_busiest_five_hours_skips_the_single_busiest_day() -> None:
    hours = [0.0] * rebalance.HOURS
    hours[10] = 500  # 第 1 天一次大批量
    hours[40], hours[42] = 60, 30  # 第 2 天：5 小时里合计 90
    hours[70], hours[76] = 50, 50  # 第 3 天：隔了 6 小时，凑不到一个窗口里
    assert rebalance.busiest(hours) == 90
    # 窗口可以跨过两天的分界。
    hours[95], hours[96] = 80, 80
    assert rebalance.busiest(hours) == 160
    assert rebalance.busiest([0.0] * rebalance.HOURS) == 0


async def _busy_together(
    session: AsyncSession, third: tuple[int, int] = (38, 62)
) -> tuple[list[Bot], RelayServer]:
    """node-1 / claude 上三位员工，账号 7 天已用 36%、窗口里共 3600 Token（7 天容量估成 10000）；
    历史读数里 5 小时涨 60 个点时 7 天涨 6 个点：一个 5 小时窗口是 7 天额度的 10%（1000 Token）。
    演示00、演示01 两天都在同一个小时各用 600，演示02 默认在别的时段用 600（`third` 是它那两次
    各在几小时前）。"""
    bots, claude, _ = await crew(session, 3)
    await account_quota(session, "claude", "a@example.com", used=(10, 36))
    session.add_all([_reading(10, 30, 90), _reading(70, 36, 30)])
    for bot, hours in ((bots[0], (26, 50)), (bots[1], (26, 50)), (bots[2], third)):
        session.add_all([_log(bot, claude, 600, hours_ago=h) for h in hours])
    await session.commit()
    return bots, claude


async def test_employees_busy_in_the_same_hours_are_split_across_accounts_of_one_ai(
    db_session: AsyncSession,
) -> None:
    await _busy_together(db_session)
    await other_relay(db_session, "node-3", "claude", used=(10, 20))
    await other_relay(db_session, "node-2", "codex", used=(5, 5))
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    # 7 天额度够用（到重置约 57%、整周 36%），但演示00 和演示01 同一个小时共用 1200，是一个
    # 5 小时窗口的 120%。挪走其中一位就够；去的是另一个 Claude 账号，不是 Codex。
    assert brief(plan) == {
        "演示00": ("node-1 / claude", "node-3 / claude", "over_5h"),
        "演示01": ("node-1 / claude", "node-1 / claude", "fits"),
        "演示02": ("node-1 / claude", "node-1 / claude", "fits"),
    }
    pools = {p["runtimes"][0]["name"]: p for p in plan.as_json()["pools"]}
    here = pools["node-1 / claude"]
    assert (here["share_5h"], here["share_5h_source"]) == (0.1, "history")
    assert (here["peak_before"], here["peak_after"]) == (120.0, 60.0)
    assert here["projected_before"] < 90 and here["week_before"] == 36.0
    # 另一个 Claude 账号没有历史：一个窗口有多大借同一种 AI 的。
    there = pools["node-3 / claude"]
    assert (there["share_5h"], there["share_5h_source"]) == (0.1, "provider")
    assert (there["peak_before"], there["peak_after"]) == (0.0, 60.0)
    # Codex 这个账号估不出一个 5 小时窗口有多大：不加这一条。
    codex = pools["node-2 / codex"]
    assert codex["share_5h"] is None and codex["peak_after"] is None


async def test_busy_hours_alone_never_move_an_employee_to_another_ai(
    db_session: AsyncSession,
) -> None:
    await _busy_together(db_session)
    await other_relay(db_session, "node-2", "codex", used=(5, 5))
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    # 同一种 AI 里没有别的账号：只是最忙的 5 小时会超，不为它换 AI，都留在原处。
    assert {name: row[2] for name, row in brief(plan).items()} == {
        "演示00": "busy_5h",
        "演示01": "busy_5h",
        "演示02": "busy_5h",
    }
    assert not any(item["changed"] for item in plan.as_json()["items"])


async def test_size_of_a_five_hour_window_comes_from_history_then_the_current_window(
    db_session: AsyncSession,
) -> None:
    """账号 5 小时已用 50%、7 天已用 40%；7 天窗口里共 4000 Token（容量 10000），其中当前
    5 小时窗口里 500。"""
    bots, claude, _ = await crew(db_session, 1)
    await account_quota(db_session, "claude", "a@example.com", used=(50, 40))
    db_session.add_all([_log(bots[0], claude, 500), _log(bots[0], claude, 3500, hours_ago=30)])
    await db_session.commit()
    actor = await manager(db_session)

    async def pool() -> dict:
        plan = await rebalance.plan(db_session, actor, datetime.now(UTC))
        return plan.as_json()["pools"][0]

    # 没有历史：当前窗口 500 Token 用了 50%，一个窗口 1000 Token，是 7 天容量的 10%。
    first = await pool()
    assert (first["share_5h"], first["share_5h_source"]) == (0.1, "window")

    # 历史里同一个窗口 5 小时涨了 60 个点、7 天涨了 12 个点：20%。换了窗口的那一步不算。
    db_session.add_all(
        [
            _reading(10, 28, 120),
            _reading(70, 40, 60),
            _reading(90, 41, 10, resets_5h=RESET_5H + timedelta(hours=5)),
        ]
    )
    await db_session.commit()
    second = await pool()
    assert (second["share_5h"], second["share_5h_source"]) == (0.2, "history")


async def test_busy_hours_move_nobody_when_moving_cannot_bring_the_peak_down(
    db_session: AsyncSession,
) -> None:
    """三位员工两天都在同一个小时各用 600：一个 5 小时窗口的 180%。另一个 Claude 账号只装得下
    一位（60%，两位就是 120%），挪走一位这边还有 120%：白挪，一位都不动。"""
    await _busy_together(db_session, third=(26, 50))
    await other_relay(db_session, "node-3", "claude", used=(10, 20))
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    assert {name: row[2] for name, row in brief(plan).items()} == {
        "演示00": "busy_5h",
        "演示01": "busy_5h",
        "演示02": "busy_5h",
    }
    pools = {p["runtimes"][0]["name"]: p for p in plan.as_json()["pools"]}
    assert (pools["node-1 / claude"]["peak_before"], pools["node-1 / claude"]["peak_after"]) == (
        180.0,
        180.0,
    )
    assert pools["node-3 / claude"]["peak_after"] == 0.0


async def test_seven_day_overflow_picks_by_seven_day_usage_not_by_busy_hours(
    db_session: AsyncSession,
) -> None:
    """Claude 账号 7 天已用 60%、容量 1500，到重置前会用到约 94%。演示00 用了 600（两天同一个
    小时各 300，是一个 5 小时窗口 150 的 200%），演示01 用了 300。"""
    bots, claude, _ = await crew(db_session, 2)
    await other_relay(db_session, "node-2", "codex", used=(5, 5))
    await account_quota(db_session, "claude", "a@example.com", used=(10, 60))
    db_session.add_all([_reading(10, 30, 90), _reading(70, 36, 30)])
    db_session.add_all(
        [
            _log(bots[0], claude, 300, hours_ago=26),
            _log(bots[0], claude, 300, hours_ago=50),
            _log(bots[1], claude, 300),
        ]
    )
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    # 7 天额度超了：挪走用量小的演示01 就够，按 7 天的用量挑。只有挪走演示00 才能把最忙的
    # 5 小时降下来，但不为这个把用量大的换到另一种 AI 上；它留在原处，原因是最忙的 5 小时会超。
    assert brief(plan) == {
        "演示00": ("node-1 / claude", "node-1 / claude", "busy_5h"),
        "演示01": ("node-1 / claude", "node-2 / codex", "over"),
    }
    here = next(p for p in plan.as_json()["pools"] if p["provider"] == "claude")
    assert here["peak_before"] == here["peak_after"] == 200.0


async def test_seven_day_overflow_stays_on_the_same_ai_even_if_busy_hours_run_over_there(
    db_session: AsyncSession,
) -> None:
    """node-1 / claude（7 天已用 60%、容量 1500）会超，挪走演示01 就够。三位员工两天都在同一个
    小时忙：演示00 各 300、演示01 各 150（都在 node-1），演示02 各 200（在 node-3 / claude）。
    node-3 的 7 天额度装得下演示01，但两位合起来是一个 5 小时窗口 300 的约 117%。Codex 空着。"""
    bots, claude, _ = await crew(db_session, 3)
    other = await other_relay(db_session, "node-3", "claude", used=(10, 4))
    await other_relay(db_session, "node-2", "codex", used=(5, 5))
    await account_quota(db_session, "claude", "a@example.com", used=(10, 60))
    db_session.add_all([_reading(10, 30, 90), _reading(70, 42, 30)])
    bots[2].relay_server_id = other.id
    for hours_ago in (26, 50):
        db_session.add_all(
            [
                _log(bots[0], claude, 300, hours_ago=hours_ago),
                _log(bots[1], claude, 150, hours_ago=hours_ago),
                _log(bots[2], other, 200, hours_ago=hours_ago),
            ]
        )
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    # 去的是另一个 Claude 账号，不是 Codex：那边最忙的 5 小时超一点，好过换 AI 丢会话。
    assert brief(plan) == {
        "演示00": ("node-1 / claude", "node-1 / claude", "busy_5h"),
        "演示01": ("node-1 / claude", "node-3 / claude", "over"),
        "演示02": ("node-3 / claude", "node-3 / claude", "busy_5h"),
    }
    there = next(
        p for p in plan.as_json()["pools"] if p["runtimes"][0]["name"] == "node-3 / claude"
    )
    assert there["share_5h_source"] == "provider" and there["peak_after"] > 90


async def test_employee_shed_for_the_seven_day_limit_returns_home_despite_busy_hours_there(
    db_session: AsyncSession,
) -> None:
    """node-2 / codex（7 天已用 65%、5 小时已用 25%）到重置前会超，挪走一位就够的只有演示00。三位
    员工两天都在相邻的小时忙，谁的最忙 5 小时都比一个 5 小时窗口（当前窗口里 100 Token 用了 25%，
    即 400）大，同一种 AI 的 node-4 只在 7 天额度上装得下：演示00 先挪过去。之后两位小的被 Claude
    接走，原处的 7 天额度又装得下演示00。"""
    bots, _, _ = await crew(db_session, 3)
    full = await other_relay(db_session, "node-2", "codex", used=(25, 65))
    await other_relay(db_session, "node-4", "codex", used=(5, 5))
    await account_quota(db_session, "claude", "a@example.com", used=(10, 50))
    for bot in bots:
        bot.relay_server_id = full.id
    db_session.add(_log(bots[0], full, 100))
    for day in (24, 48):
        db_session.add_all(
            [
                _log(bots[0], full, 1050, hours_ago=day + 2),
                _log(bots[1], full, 450, hours_ago=day + 3),
                _log(bots[2], full, 450, hours_ago=day + 4),
            ]
        )
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    # 演示00 回原处只看 7 天额度：那里最忙的 5 小时本来就超，不因为这个把它留在别的账号上。
    assert brief(plan) == {
        "演示00": ("node-2 / codex", "node-2 / codex", "fits"),
        "演示01": ("node-2 / codex", "node-1 / claude", "priority"),
        "演示02": ("node-2 / codex", "node-1 / claude", "priority"),
    }
    home = next(p for p in plan.as_json()["pools"] if p["runtimes"][0]["name"] == "node-2 / codex")
    assert home["share_5h_source"] == "window" and home["peak_after"] > 90


async def test_oversized_claude_employee_relieves_on_same_ai_instead_of_opencode(
    db_session: AsyncSession,
) -> None:
    """原 Claude 账号已用 99%（容量 1000），单员工周用量 1900；另一个空闲 Claude 账号容量 2000
    （放进去整周 95%，略超 90%），同时有不计量的 OpenCode。应走同底座减压到另一个 Claude，
    而不是因为超过 90% 就直接掉进 OpenCode。"""
    bots, claude, _ = await crew(db_session, 1)
    spare = await other_relay(db_session, "node-2", "claude", used=(0, 10))
    await other_relay(db_session, "node-3", "opencode", used=None)
    await account_quota(db_session, "claude", "a@example.com", used=(10, 99))
    db_session.add_all(
        [
            _log(bots[0], claude, 990),
            _log(bots[0], claude, 910, hours_ago=120),
            _log(bots[0], spare, 200),
        ]
    )
    # 校准后：node-1/claude 窗口 990/99%=1000（bots[0] 周总 2100 含 spare 那 200），
    # node-2/claude 窗口 200/10%=2000 → 放进去整周 105%，远优于原号 210% 且同底座。
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    assert brief(plan) == {"演示00": ("node-1 / claude", "node-2 / claude", "over")}


async def test_cross_ai_overflow_stages_antigravity_before_opencode_and_keeps_giant_on_claude(
    db_session: AsyncSession,
) -> None:
    """node-1/claude（已用 88%，容量 2000）上有一位超大员工（1800）、一位中等员工（400）和一位
    极小员工（2）；Antigravity（容量 1000，已用 10%）装得下中等员工但装不下超大员工；OpenCode
    不计量。中等员工应去 Antigravity，超大员工留在 Claude 不被踢进 OpenCode，极小员工不跟着折腾。"""
    bots, claude, _ = await crew(db_session, 3)
    agy = await other_relay(db_session, "node-2", "antigravity", used=(5, 10))
    await other_relay(db_session, "node-3", "opencode", used=None)
    await account_quota(db_session, "claude", "a@example.com", used=(10, 88))
    db_session.add_all(
        [
            _log(bots[0], claude, 1460),
            _log(bots[0], claude, 340, hours_ago=120),
            _log(bots[1], claude, 298),
            _log(bots[1], claude, 102, hours_ago=120),
            _log(bots[2], claude, 2),
            _log(bots[0], agy, 100, hours_ago=140),
        ]
    )
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    assert brief(plan) == {
        "演示00": ("node-1 / claude", "node-1 / claude", "no_better"),
        "演示01": ("node-1 / claude", "node-2 / antigravity", "over"),
        "演示02": ("node-1 / claude", "node-1 / claude", "no_better"),
    }


async def test_tight_claude_prefers_antigravity_and_codex_and_uses_opencode_only_when_all_full(
    db_session: AsyncSession,
) -> None:
    """原 Claude 账号已用 99%（容量 1000），单员工用量 1200：Antigravity 还有余量时先去
    Antigravity（即使放进去超 90%），而不是跳过 Antigravity/Codex 去 OpenCode；只有所有有计量
    底座都满员时，才落到 OpenCode。"""
    bots, claude, _ = await crew(db_session, 1)
    agy = await other_relay(db_session, "node-2", "antigravity", used=(5, 10))
    codex = await other_relay(db_session, "node-3", "codex", used=(5, 10))
    await other_relay(db_session, "node-4", "opencode", used=None)
    await account_quota(db_session, "claude", "a@example.com", used=(10, 99))
    db_session.add_all(
        [
            _log(bots[0], claude, 990),
            _log(bots[0], claude, 210, hours_ago=120),
            _log(bots[0], agy, 100, hours_ago=140),
            _log(bots[0], codex, 100, hours_ago=140),
        ]
    )
    await db_session.commit()
    actor = await manager(db_session)

    # Antigravity 有余量 → 先去 Antigravity。
    first = await rebalance.plan(db_session, actor, datetime.now(UTC))
    assert brief(first) == {"演示00": ("node-1 / claude", "node-2 / antigravity", "over")}

    # Antigravity 满了、Codex 还有余量 → 去 Codex。
    agy.rate_limit_7d_used_pct = Decimal("95")
    await db_session.commit()
    second = await rebalance.plan(db_session, actor, datetime.now(UTC))
    assert brief(second) == {"演示00": ("node-1 / claude", "node-3 / codex", "over")}

    # 所有有计量底座（Antigravity、Codex）都满了 → 实在没有量，落到 OpenCode。
    codex.rate_limit_7d_used_pct = Decimal("95")
    await db_session.commit()
    third = await rebalance.plan(db_session, actor, datetime.now(UTC))
    assert brief(third) == {"演示00": ("node-1 / claude", "node-4 / opencode", "over")}


async def test_exhausted_claude_oversized_employee_falls_back_to_open_claude_before_opencode(
    db_session: AsyncSession,
) -> None:
    """原 Claude 账号已用完（100%），员工用量超过另一个空闲 Claude 账号的 90% 上限，但该 Claude
    账号仍有充足余量（已用 10%）：必须优先同底座落到这个 Claude，而不是因为 OpenCode 不计量就
    跳去 OpenCode。"""
    bots, claude, _ = await crew(db_session, 1)
    spare = await other_relay(db_session, "node-2", "claude", used=(5, 10))
    await other_relay(db_session, "node-3", "opencode", used=None)
    await account_quota(db_session, "claude", "a@example.com", used=(10, 100))
    db_session.add_all([_log(bots[0], claude, 1000), _log(bots[0], spare, 100, hours_ago=140)])
    await db_session.commit()
    actor = await manager(db_session)

    plan = await rebalance.plan(db_session, actor, datetime.now(UTC))

    assert brief(plan) == {"演示00": ("node-1 / claude", "node-2 / claude", "exhausted")}
