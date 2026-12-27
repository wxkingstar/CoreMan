"""人发起的切换（迁出节点、限流卡片、调度员代换）：固定了模型的员工不换模型；迁出途中情况变了的
员工不再排作业，写明原因。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch, evacuate
from coreman.core.db.models import Bot, InteractionState, RelayServer
from coreman.core.db.session import make_session_factory
from coreman.core.relay.models import effective_models, load_catalog
from coreman.core.work_tasks import runtime_switch, tools
from tests.fakes.fake_relay import FakeRelay
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import crew, manager, run, switch_tasks
from tests.integration.test_chat_handler import chat_task, stream_of
from tests.integration.test_chat_handler import run as run_turn
from tests.integration.test_dispatcher_runtime_switch import _cap, _setup
from tests.integration.test_rate_limit_switch import _creator_identity, _second_relay
from tests.integration.test_rebalance_destinations_and_queue import changed_while_waiting
from tests.integration.worker_helpers import seed_bot


async def without_his_model(session: AsyncSession, relay: RelayServer, bot: Bot) -> None:
    """`relay` 只提供同一种 AI 的别的模型。"""
    offered = effective_models(relay, await load_catalog(session))
    assert bot.model in offered
    relay.supported_models_mode = "restricted"
    relay.supported_models = [model for model in offered if model != bot.model][:1]
    assert relay.supported_models


async def test_evacuation_leaves_a_pinned_employee_rather_than_change_its_model(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    (bot,), _, node = await crew(db_session, 1)
    bot.model_pinned = True
    await other_relay(db_session, "node-2", "codex")
    await without_his_model(db_session, await other_relay(db_session, "node-3"), bot)
    actor = await manager(db_session)

    # 允许换到另一种 AI 也不行：两处都没有他固定的那个模型。
    (item,) = (await run(db_engine, node, actor, cross_backend=True)).items
    assert (item.status, item.reason) == ("no_candidate", evacuate.NO_CANDIDATE)
    assert await switch_tasks(db_session) == []

    # 有一处提供他的模型，哪怕余量最紧也去那里。
    keeps = await other_relay(db_session, "node-4", used=(60, 60))
    await db_session.commit()
    (item,) = (await run(db_engine, node, actor, cross_backend=True)).items
    assert (item.status, item.target_runtime) == ("queued", "node-4 / claude")
    (job,) = await switch_tasks(db_session)
    assert job.payload["target_relay_server_id"] == str(keeps.id)


async def test_limit_card_never_offers_a_pinned_employee_a_place_without_its_model(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    bot.model_pinned = True
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("100"), Decimal("80")
    relay.rate_limit_probed_at = datetime.now(UTC)
    await without_his_model(db_session, await _second_relay(db_session), bot)
    await _creator_identity(db_session, bot)

    turn = await chat_task(db_session, bot, "跑一下")
    await run_turn(db_engine, turn, FakeRelay("rate_limit"))

    assert (await stream_of(db_session, turn.id)).pending_card is None
    assert (await db_session.scalar(select(InteractionState))) is None

    keeps = await other_relay(db_session, "node-3", used=(60, 60))
    await db_session.commit()
    turn = await chat_task(db_session, bot, "再跑一下")
    await run_turn(db_engine, turn, FakeRelay("rate_limit"))

    assert (await stream_of(db_session, turn.id)).pending_card is not None
    offer = await db_session.scalar(select(InteractionState))
    assert offer is not None and offer.state["target_relay_id"] == str(keeps.id)


async def test_dispatcher_cannot_propose_a_pinned_employee_a_place_without_its_model(
    db_session: AsyncSession,
) -> None:
    env = await _setup(db_session, 1)
    (bot,) = env.bots
    bot.model_pinned = True
    await other_relay(db_session, "node-3", "codex")
    await without_his_model(db_session, env.target, bot)
    await other_relay(db_session, "node-4", used=(60, 60))
    await db_session.commit()

    async def propose(target: str) -> dict[str, Any]:
        result = await tools.invoke(
            db_session,
            _cap(env, env.ops),
            env.lead,
            "propose_runtime_switch",
            {"bots": [bot.bot_key], "target": target},
        )
        await db_session.commit()
        return result

    for target, reason in (
        ("node-2 / claude", runtime_switch.NO_TARGET),
        ("node-3 / codex", runtime_switch.NO_TARGET),
        ("codex", runtime_switch.PINNED),
    ):
        refused = await propose(target)
        assert refused["error"] == "nothing_to_switch", target
        assert [e["cannot_switch"] for e in refused["employees"]] == [reason], target
    assert (await db_session.scalar(select(InteractionState))) is None

    accepted = await propose("node-4 / claude")
    assert accepted["status"] == "pending_confirmation"
    assert [(e["to"], e["model"]) for e in accepted["employees"]] == [
        ("node-4 / claude", bot.model)
    ]


def _disabled(bot: Bot, elsewhere: RelayServer) -> None:
    bot.enabled = False


def _elsewhere(bot: Bot, elsewhere: RelayServer) -> None:
    bot.relay_server_id = elsewhere.id


Change = Callable[[Bot, RelayServer], None]


async def test_evacuation_says_whose_workspace_is_not_ready(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """工作目录还没建好（没有切换在进行）：排了作业也必然失败，不排，报告里写明是这个原因。"""
    bots, _, node = await crew(db_session, 3)
    bots[0].workspace_state = "pending"
    # 初始化卡住、期限已过：不算有操作在进行，但目录还是没好。
    bots[1].workspace_state = "initializing"
    bots[1].workspace_deadline = datetime.now(UTC) - timedelta(minutes=1)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    report = await run(db_engine, node, actor)

    assert [(i.bot_name, i.status, i.reason) for i in report.items] == [
        ("演示00", "skipped", "工作目录不是就绪状态"),
        ("演示01", "skipped", "工作目录不是就绪状态"),
        ("演示02", "queued", None),
    ]
    assert [t.bot_id for t in await switch_tasks(db_session)] == [bots[2].id]


@pytest.mark.parametrize("change", [_disabled, _elsewhere, None], ids=["off", "moved", "deleted"])
async def test_preview_drops_an_employee_that_changed_after_its_targets_were_listed(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: Change | None,
) -> None:
    (bot, _), _, node = await crew(db_session, 2)
    await other_relay(db_session, "node-2")
    # 被换去的不是这次给他选的那一处。
    elsewhere = await other_relay(db_session, "node-3", used=(60, 60))
    actor = await manager(db_session)
    bot_id, real = bot.id, auto_switch.origin_of
    changed: list[bool] = []

    async def origin_of(*args: Any) -> auto_switch.Origin:
        # 候选刚排好、还没逐个校验：这时另一个人停用、换走或删掉了演示00。
        if not changed:
            changed.append(True)
            async with make_session_factory(db_engine)() as other:
                row = await other.get(Bot, bot_id)
                assert row is not None
                if change is None:
                    await other.delete(row)
                else:
                    change(row, elsewhere)
                await other.commit()
        return await real(*args)

    monkeypatch.setattr(auto_switch, "origin_of", origin_of)

    report = await run(db_engine, node, actor, dry_run=True)

    assert [(i.bot_name, i.status, i.reason) for i in report.items] == [
        ("演示00", "skipped", evacuate.MOVED),
        ("演示01", "planned", None),
    ]


@pytest.mark.parametrize("change", [_disabled, _elsewhere], ids=["off", "moved"])
async def test_no_job_for_an_employee_someone_else_changed_at_that_moment(
    db_engine: AsyncEngine, db_session: AsyncSession, change: Change
) -> None:
    """校验都过了、正等这位员工的锁，别人的改动先提交了：不排作业，报告里写明他没有迁。"""
    (bot,), _, node = await crew(db_session, 1)
    await other_relay(db_session, "node-2")
    elsewhere = await other_relay(db_session, "node-3")
    actor = await manager(db_session)

    report = await changed_while_waiting(
        db_engine, bot.id, lambda row: change(row, elsewhere), run(db_engine, node, actor)
    )

    assert [(i.status, i.reason) for i in report.items] == [("skipped", evacuate.MOVED)]
    assert await switch_tasks(db_session) == []
