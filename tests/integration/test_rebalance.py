"""重新分配运行时：按账号剩余额度与员工用量算方案、固定模型、把选中的员工排成切换作业。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch, rebalance
from coreman.core.db.models import Bot, ChatLog, RelayServer
from coreman.core.db.session import make_session_factory
from tests.integration.auto_switch_helpers import account_quota, other_relay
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
    await account_quota(db_session, "claude", "a@example.com", used=(10, 72))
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
