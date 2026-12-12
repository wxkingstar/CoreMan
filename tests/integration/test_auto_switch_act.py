"""ensure_capacity：当前席位的账号用完时换运行时，并告诉调用方这一轮怎么办。"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch, auto_switch_act, switch_relay
from coreman.core.bots.auto_switch_act import Act, ensure_capacity
from coreman.core.bus import tasks
from coreman.core.chat import sessions
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AuditLog,
    AutoSwitchEvent,
    Bot,
    ChatLog,
    ChatSession,
    OutboxItem,
    RuntimeNode,
    Setting,
    Task,
    Team,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.relay import accounts, seat_probe, seat_switch
from coreman.core.relay.agent_client import AgentError
from coreman.core.settings_store import SettingsStore
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.integration.auto_switch_helpers import (
    SeatAgent,
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.worker_helpers import MASTER, build_ctx, seed_bot

S1, S2 = "aaaaaaaaaaaa", "bbbbbbbbbbbb"
SOON = timedelta(hours=2)


@pytest.fixture(autouse=True)
def prepared(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """这里只看切换的决定与记录；搬文件、搬记忆另有用例覆盖，不连节点。返回每次「准备目标目录」
    收到的参数。"""
    calls: list[dict] = []

    async def not_configured(*_args: object, **kwargs: object) -> tuple[str, bool, set]:
        calls.append(kwargs)
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)
    return calls


async def scene(  # type: ignore[no-untyped-def]
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *seats: dict, mode: str = "on"
):
    """员工在 node-1 / claude 上，当前席位的账号 a@example.com 已知用完（两小时后恢复）。"""
    bot, relay, _ = await seed_bot(session)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    listed = [seat("default", "a@example.com", active=True), *seats]
    await bring_online(session, node, {"claude": backend(*listed), "codex": backend()})
    await account_quota(
        session, "claude", "a@example.com", used=(40, 40), exhausted_until=datetime.now(UTC) + SOON
    )
    await set_mode(session, mode)
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    monkeypatch.setattr(seat_probe, "call_agent", agent)
    return bot, relay, node, agent


async def act(db_engine: AsyncEngine, bot: Bot, **kw: object) -> Act:
    factory = make_session_factory(db_engine)
    values: dict = {"trigger": "pre_turn", "now": datetime.now(UTC), "session_key": "zs", **kw}
    return await ensure_capacity(
        factory, SettingsStore(factory), Cipher(MASTER), bot_id=bot.id, **values
    )


async def events(session: AsyncSession) -> list[AutoSwitchEvent]:
    rows = await session.execute(
        select(AutoSwitchEvent)
        .order_by(AutoSwitchEvent.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def switch_tasks(session: AsyncSession) -> list[Task]:
    rows = await session.execute(select(Task).where(Task.kind == "relay_switch").order_by(Task.id))
    return list(rows.scalars())


async def run_switch(db_engine: AsyncEngine, session: AsyncSession) -> Task:
    """认领并执行排着的那个切换作业，返回执行后的任务。"""
    (task,) = await switch_tasks(session)
    task.status = "claimed"
    await session.commit()
    await RelaySwitchHandler().run(build_ctx(db_engine, task))
    done = await session.get(Task, task.id, populate_existing=True)
    assert done is not None
    return done


async def served_model(session: AsyncSession) -> str:
    """目录里 Claude 的默认模型：别的 Claude 实例也提供它，换过去模型不变。"""
    from coreman.core.relay.models import default_model, load_catalog

    model = default_model("claude", await load_catalog(session))
    assert model is not None
    return model


@pytest.mark.parametrize("mode", ["off", "observe"])
async def test_nothing_happens_unless_the_platform_mode_is_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), mode=mode)
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    assert await act(db_engine, bot) == Act("off")
    assert agent.calls == [] and await events(db_session) == []


async def test_bot_that_opted_out_and_healthy_account_are_left_alone(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    bot.auto_switch = "off"
    await db_session.commit()
    assert await act(db_engine, bot) == Act("off")
    bot.auto_switch = "on"
    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.exhausted_until = None
    await db_session.commit()
    # 当前账号没用完：不换。防来回切换靠的就是这一条。
    assert await act(db_engine, bot) == Act("healthy")
    assert agent.calls == [] and await events(db_session) == []


async def test_switches_to_another_seat_and_records_it(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    await db_session.commit()
    assert await act(db_engine, bot) == Act("seat")
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S1
    assert node.capabilities["claude"]["account"] == "b@example.com"
    # 实例上的额度换成了新席位账号的。
    await db_session.refresh(relay)
    assert float(relay.rate_limit_7d_used_pct) == 30.0
    (row,) = await events(db_session)
    assert (row.trigger, row.mode, row.outcome, row.lossy) == ("pre_turn", "on", "switched", False)
    assert (row.from_seat_id, row.from_account) == ("default", "a@example.com")
    assert (row.tier, row.kind, row.target_seat_id, row.target_account) == (
        1,
        "seat",
        S1,
        "b@example.com",
    )
    assert row.duration_ms is not None and row.error is None
    # 审计与手动切换同一个动作，操作人是平台。
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "runtime.seat_activate"))
    ).scalar_one()
    assert (audit.actor_id, audit.actor_login, audit.target_id) == (
        None,
        "auto-switch",
        str(node.id),
    )
    assert audit.diff == {"seat": ["default", S1], "bot": [None, str(bot.id)]}
    # 换好之后当前账号有余量：再来一次什么都不做。
    assert await act(db_engine, bot) == Act("healthy")
    assert len(agent.calls) == 1


async def test_failing_to_record_a_seat_switch_keeps_the_switch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    await db_session.commit()
    original = auto_switch.record

    async def broken(*args: object, **kwargs: object) -> AutoSwitchEvent:
        if kwargs.get("outcome") == "switched":
            raise RuntimeError("boom")
        return await original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(auto_switch, "record", broken)
    # 节点已经换了席位：记录写不进去也不能把平台这边的席位和额度回滚。
    assert await act(db_engine, bot) == Act("seat")
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S1
    await db_session.refresh(relay)
    assert float(relay.rate_limit_7d_used_pct) == 30.0
    assert await events(db_session) == []


async def test_seat_guard_is_released_when_the_body_raises(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, relay, _ = await seed_bot(db_session)
    factory = make_session_factory(db_engine)
    with pytest.raises(RuntimeError):
        async with seat_switch.guard(factory, relay.runtime_node_id, "claude"):
            raise RuntimeError("boom")
    async with seat_switch.guard(
        factory, relay.runtime_node_id, "claude", wait_seconds=0.2, poll_seconds=0.05
    ):
        pass


async def test_seat_activation_commits_before_it_calls_the_node(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await db_session.commit()
    factory = make_session_factory(db_engine)
    seen: list[bool] = []
    async with factory() as session:
        fresh = await session.get(type(relay), relay.id)
        assert fresh is not None

        async def call(operation: str, payload: dict) -> dict:
            # 等节点期间这条会话不占着事务（也就不占着锁）。
            seen.append(session.in_transaction())
            return await agent(fresh, None, operation, payload)

        await seat_switch.activate(session, node.id, fresh, "claude", S1, call)
        await session.commit()
    assert seen == [False]


async def test_unexpected_error_in_an_automatic_job_releases_the_fence_and_is_recorded(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.runtime.worker import relay_switch as handler_module

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    assert await act(db_engine, bot) == Act("relay", started=True)

    async def broken(session: AsyncSession, *, bot: Bot, **_kwargs: object) -> None:
        bot.workspace_state = "migrating"
        await session.commit()
        raise RuntimeError("boom")

    monkeypatch.setattr(handler_module, "switch_relay", broken)
    with pytest.raises(RuntimeError):
        await run_switch(db_engine, db_session)
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id and bot.workspace_state == "ready"
    (event,) = await events(db_session)
    assert (event.outcome, event.target_relay_id) == ("failed", spare.id)
    assert event.error == "切换中断：RuntimeError"


async def test_manual_job_without_an_origin_behaves_as_before(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧版服务端排的切换作业载荷里没有 origin：不复查、不记自动切换记录，照常换。"""
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()

    async def never(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("不该复查")

    monkeypatch.setattr(auto_switch_act, "recheck", never)
    await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="relay_switch",
            payload={"user_id": str(bot.created_by), "target_relay_server_id": str(spare.id)},
        ),
    )
    await db_session.commit()
    done = await run_switch(db_engine, db_session)
    assert done.status == "succeeded" and done.result["ok"] is True
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id and relay.id != spare.id
    assert await events(db_session) == []


async def test_seat_without_a_reading_is_probed_before_it_is_chosen(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), seat(S2, "c@example.com")
    )
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seat_quota_probe_v1": True},
    }
    await db_session.commit()
    # 第一个席位读不到额度：跳过；第二个读到了：用它。
    readings = iter([{"read_status": "no_data"}, {"seven_day": {"used_percentage": 12.5}}])
    original = agent.__call__

    async def probing(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        if operation == "seat-quota-probe":
            agent.quota = next(readings)
        return await original(relay, cipher, operation, payload)

    monkeypatch.setattr(auto_switch_act, "call_agent", probing)
    monkeypatch.setattr(seat_probe, "call_agent", probing)
    assert await act(db_engine, bot) == Act("seat")
    assert agent.calls == [
        ("seat-quota-probe", {"seat_id": S1}),
        ("seat-quota-probe", {"seat_id": S2}),
        ("seat-activate", {"seat_id": S2}),
    ]
    skipped, switched = await events(db_session)
    assert (skipped.outcome, skipped.target_seat_id) == ("skipped", S1)
    assert "读不到额度" in (skipped.error or "")
    assert (switched.outcome, switched.target_seat_id) == ("switched", S2)


async def test_failed_seat_falls_through_to_another_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    agent.fail = AgentError("席位操作未完成", detail="该席位未登录，请先登录")
    assert await act(db_engine, bot) == Act("relay", started=True)
    # 换席位失败：当前席位没变，记一条原因；接着排了换实例的作业。
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == "default"
    (failed,) = await events(db_session)
    assert (failed.outcome, failed.kind, failed.target_seat_id) == ("failed", "seat", S1)
    assert failed.error == "席位操作未完成"
    (task,) = await switch_tasks(db_session)
    assert (task.status, task.lane, task.priority, task.user_id) == (
        "queued",
        "normal",
        5,
        bot.created_by,
    )
    assert task.payload["origin"] == "auto"
    assert task.payload["user_id"] == str(bot.created_by)
    assert task.payload["target_relay_server_id"] == str(spare.id)
    assert task.payload["workspace_mode"] == "copy" and "chat_id" not in task.payload
    assert task.payload["auto"]["trigger"] == "pre_turn"
    assert task.payload["auto"]["origin"] == {
        "relay_id": str(relay.id),
        "seat_id": "default",
        "account": "a@example.com",
    }
    assert task.payload["auto"]["candidate"]["relay_id"] == str(spare.id)
    # 作业还在排队：别的轮次等它，不再排第二个，也不再去碰刚失败的席位。
    assert await act(db_engine, bot) == Act("relay")
    assert len(await switch_tasks(db_session)) == 1
    assert agent.operations() == ["seat-activate"]


async def test_automatic_relay_switch_runs_as_the_creator_without_a_receipt(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    bot.model = await served_model(db_session)
    await db_session.commit()
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    assert await act(db_engine, bot, trigger="limit_hit") == Act("relay", started=True)
    done = await run_switch(db_engine, db_session)
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    # 模型没变：不发回执，也不提醒换过模型。
    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None and row.switch_notice is None
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome, event.kind, event.tier, event.lossy) == (
        "limit_hit",
        "switched",
        "relay",
        3,
        False,
    )
    assert (event.from_relay_id, event.target_relay_id) == (relay.id, spare.id)
    assert event.duration_ms is not None and event.duration_ms >= 0
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
    ).scalar_one()
    assert (audit.actor_id, audit.actor_login) == (None, "auto-switch")
    assert done.status == "succeeded"


async def test_same_backend_switch_that_changes_the_model_is_announced_too(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    # 员工用的模型目标实例不提供：换过去落到这种 AI 的默认模型，底座没变。
    before, default = bot.model, await served_model(db_session)
    assert before != default
    assert await act(db_engine, bot) == Act("relay", started=True)
    await run_switch(db_engine, db_session)
    await db_session.refresh(bot)
    assert (bot.relay_server_id, bot.model) == (spare.id, default)
    (event,) = await events(db_session)
    assert (event.outcome, event.lossy) == ("switched", False)
    assert event.detail["model"] == [before, default]
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None and row.switch_notice == default


async def test_cross_backend_switch_marks_every_session_for_one_notice(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, _ = await scene(db_session, monkeypatch)
    codex = await other_relay(db_session, "node-1", "codex", node=node)
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    assert await act(db_engine, bot) == Act("relay", started=True)
    await run_switch(db_engine, db_session)
    await db_session.refresh(bot)
    assert bot.relay_server_id == codex.id and bot.model.startswith("codex/")
    (event,) = await events(db_session)
    assert (event.outcome, event.tier, event.lossy) == ("switched", 4, True)
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None and row.switch_notice == bot.model
    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []
    # 取走一次就清空。
    taken = await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="zs")
    assert taken == bot.model
    assert await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="zs") is None


async def test_relay_switch_refused_by_the_rules_is_recorded_and_not_retried(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    assert await act(db_engine, bot) == Act("relay", started=True)
    (task,) = await switch_tasks(db_session)
    # 作业开始前目标被停用了。
    spare.is_active = False
    task.status = "claimed"
    await db_session.commit()
    await RelaySwitchHandler().run(build_ctx(db_engine, task))
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id
    (event,) = await events(db_session)
    assert (event.outcome, event.kind, event.target_relay_id) == ("failed", "relay", spare.id)
    assert event.error == "目标运行时未注册或不可用"
    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []
    # 目标恢复了也先不再试它（半小时内）：没有别的候选，只能等。
    spare.is_active = True
    await db_session.commit()
    result = await act(db_engine, bot)
    assert result.kind == "wait" and len(await switch_tasks(db_session)) == 1


STALE = {
    "recovered": "当前账号已有余量，不用换了",
    "mode": "自动换运行时已关闭",
    "opted_out": "自动换运行时已关闭",
    "moved": "员工已不在原来的运行时上",
    "target_full": "目标账号的额度已用完",
    "target_offline": "目标运行时已离线或正在下线",
    "target_draining": "目标运行时已离线或正在下线",
    "target_unhealthy": "目标运行时状态异常",
}


@pytest.mark.parametrize("change", list(STALE))
async def test_queued_switch_is_dropped_when_things_changed_before_it_ran(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
    change: str,
) -> None:
    from decimal import Decimal

    from coreman.core.db.models import Setting

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    elsewhere = await other_relay(db_session, "node-3", used=(90, 90))
    await db_session.commit()
    assert await act(db_engine, bot) == Act("relay", started=True)
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(spare.id)
    # 作业排队、等上一轮结束的工夫，情况变了。
    if change == "recovered":
        row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
        assert row is not None
        row.exhausted_until = None
    elif change == "mode":
        setting = await db_session.get(Setting, "auto_switch_mode")
        assert setting is not None
        setting.value = "observe"
    elif change == "opted_out":
        bot.auto_switch = "seat_only"
    elif change == "moved":
        bot.relay_server_id = elsewhere.id
    elif change in ("target_offline", "target_draining"):
        target_node = await db_session.get(RuntimeNode, spare.runtime_node_id)
        assert target_node is not None
        if change == "target_offline":
            target_node.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
        else:
            target_node.draining = True
    elif change == "target_unhealthy":
        spare.health_status = "down"
    else:
        spare.rate_limit_5h_used_pct = Decimal("100")
    await db_session.commit()
    done = await run_switch(db_engine, db_session)
    # 不换了：绑定不动，没有进入迁移，记一条跳过和原因；作业本身正常结束。
    assert done.status == "succeeded" and done.result["ok"] is False
    assert prepared == []
    await db_session.refresh(bot)
    assert bot.relay_server_id == (elsewhere.id if change == "moved" else relay.id)
    assert bot.workspace_state == "ready"
    (event,) = await events(db_session)
    assert (event.outcome, event.kind, event.target_relay_id) == ("skipped", "relay", spare.id)
    assert event.error == STALE[change]
    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []


async def test_switch_decided_on_a_limit_hit_alone_goes_ahead_while_the_seat_is_the_same(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    # 账号没被记成用完（节点没报账号时就是这样）：这次决定凭的是撞限本身。
    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.exhausted_until = None
    await db_session.commit()
    hit = {"trigger": "limit_hit", "hit": True, "hit_seat": "default"}
    assert await act(db_engine, bot, **hit) == Act("relay", started=True)
    (task,) = await switch_tasks(db_session)
    assert task.payload["auto"]["hit"] is True
    # 席位没变：作业开始时照常换。
    await run_switch(db_engine, db_session)
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    (event,) = await events(db_session)
    assert event.outcome == "switched"


async def test_switch_decided_on_a_limit_hit_is_dropped_after_someone_changed_the_seat(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, node, _ = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.exhausted_until = None
    await db_session.commit()
    hit = {"trigger": "limit_hit", "hit": True, "hit_seat": "default"}
    assert await act(db_engine, bot, **hit) == Act("relay", started=True)
    # 作业开始前管理员给这台节点加了一个席位并换了过去：新账号有余量，不用再换实例。
    await bring_online(
        db_session,
        node,
        {
            "claude": backend(
                seat("default", "a@example.com"), seat(S1, "b@example.com", active=True)
            )
        },
    )
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    await run_switch(db_engine, db_session)
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id
    (event,) = await events(db_session)
    assert (event.outcome, event.error) == ("skipped", "当前账号已有余量，不用换了")


async def test_automatic_switch_probes_the_directory_even_when_nodes_are_known_to_share_it(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
) -> None:
    from coreman.core.relay import node_links

    bot, _, node, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    # 以前某次换运行时探测过：两台节点是共享盘上的同一份目录（按节点对记，可能来自别的员工）。
    await node_links.record(db_session, node.id, spare.runtime_node_id, True, datetime.now(UTC))
    await db_session.commit()
    assert await act(db_engine, bot) == Act("relay", started=True)
    (task,) = await switch_tasks(db_session)
    assert task.payload["auto"]["candidate"]["tier"] == 2
    await run_switch(db_engine, db_session)
    # 「共享」只用来排先后：换的时候照样走完整的准备流程，由它现场探测、需要时复制。
    (call,) = prepared
    assert call["mode"] == "copy"


async def test_failing_to_record_the_result_does_not_undo_the_switch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    assert await act(db_engine, bot) == Act("relay", started=True)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch, "record", boom)
    done = await run_switch(db_engine, db_session)
    assert done.status == "succeeded" and done.result["ok"] is True
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id and bot.workspace_state == "ready"
    assert await events(db_session) == []


async def test_nowhere_to_go_waits_until_the_earliest_recovery(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    now = datetime.now(UTC)
    # 另一个席位的账号更早恢复：等到它。
    earlier = now + timedelta(minutes=40)
    await account_quota(db_session, "claude", "b@example.com", used=None, exhausted_until=earlier)
    await db_session.commit()
    first = await act(db_engine, bot, now=now)
    assert first == Act("wait", resume_at=earlier, first=True)
    assert agent.calls == []
    (row,) = await events(db_session)
    assert (row.outcome, row.kind, row.resume_at, row.error) == ("waiting", None, earlier, None)
    assert row.detail["session_key"] == "zs" and row.detail["waits"] == 1
    # 同一个会话在同一次事件里再等：不算第一次，只更新那条记录。
    again = await act(db_engine, bot, now=now + timedelta(minutes=5))
    assert again == Act("wait", resume_at=earlier, first=False)
    (row,) = await events(db_session)
    assert row.detail["waits"] == 2
    # 另一个会话各算各的。
    other = await act(db_engine, bot, now=now + timedelta(minutes=5), session_key="group-1")
    assert other.first is True and len(await events(db_session)) == 2
    # 上次预计恢复之后很久又没余量（另一个席位又撞了限）：是新的一次事件。
    spare = await db_session.get(accounts.RuntimeAccount, ("claude", "b@example.com"))
    assert spare is not None
    spare.exhausted_until = now + timedelta(hours=3)
    await db_session.commit()
    later = await act(db_engine, bot, now=earlier + timedelta(minutes=30))
    assert later.first is True and len(await events(db_session)) == 3


async def test_unknown_recovery_time_backs_off(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, _ = await scene(db_session, monkeypatch)
    # 节点没报账号：撞了限也记不到账号上，不知道什么时候恢复。
    await bring_online(db_session, node, {"claude": {"installed": True, "login": "ready"}})
    await db_session.commit()
    now = datetime.now(UTC)
    first = await act(db_engine, bot, trigger="limit_hit", hit=True, now=now)
    assert first == Act("wait", resume_at=now + timedelta(minutes=30), first=True)
    second_at = now + timedelta(minutes=31)
    second = await act(db_engine, bot, trigger="limit_hit", hit=True, now=second_at)
    assert second == Act("wait", resume_at=second_at + timedelta(hours=1), first=False)
    # 没撞限的轮次（开轮前）看不出这个账号用完了：照常跑。
    assert await act(db_engine, bot, now=now) == Act("healthy")


async def test_all_candidates_failing_is_recorded_as_a_failure(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    agent.fail = AgentError("席位操作未完成")
    now = datetime.now(UTC)
    result = await act(db_engine, bot, now=now)
    assert result.kind == "wait" and result.first is True
    # 失败的候选过了重试间隔会再试：比当前账号恢复（两小时后）早。
    assert result.resume_at == now + auto_switch_act.RETRY_AFTER
    attempt, final = await events(db_session)
    assert (attempt.outcome, attempt.kind) == ("failed", "seat")
    # 收口的那条没有目标：候选都没换成。告警按它报「自动切换失败」。
    assert (final.outcome, final.kind, final.error) == ("failed", None, "所有候选都没有换成")
    assert final.resume_at == result.resume_at


async def test_wait_behind_a_long_exhaustion_retries_a_failed_candidate_first(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    now = datetime.now(UTC)
    # 当前账号五天后才恢复；另一个席位有余量，只是这次没换成。
    current = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
    assert current is not None
    current.exhausted_until = now + timedelta(days=5)
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    agent.fail = AgentError("席位操作未完成")
    first = await act(db_engine, bot, now=now)
    assert first == Act("wait", resume_at=now + auto_switch_act.RETRY_AFTER, first=True)
    # 重试间隔之内再来：候选被跳过（不重试），等待时间仍按它可以再试的时刻算。
    later = now + timedelta(minutes=5)
    again = await act(db_engine, bot, now=later)
    assert again.kind == "wait" and again.resume_at == later + auto_switch_act.RETRY_AFTER


async def test_a_message_stops_switching_after_three_times(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    result = await act(db_engine, bot, switches=3)
    assert result.kind == "wait" and agent.calls == []
    (row,) = await events(db_session)
    assert row.outcome == "waiting"


async def test_limit_hit_on_a_seat_that_was_already_switched_away_changes_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 别人刚把席位换到了 S1；这一轮是换之前在 default 上开的，现在才撞限。
    bot, _, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await bring_online(
        db_session,
        node,
        {
            "claude": backend(
                seat("default", "a@example.com"), seat(S1, "b@example.com", active=True)
            )
        },
    )
    await db_session.commit()
    result = await act(db_engine, bot, trigger="limit_hit", hit=True, hit_seat="default")
    assert result == Act("healthy")
    assert agent.calls == [] and await events(db_session) == []


async def test_second_bot_waits_for_the_seat_switch_in_flight(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    monkeypatch.setattr(auto_switch_act, "SEAT_POLL_SECONDS", 0.05)
    factory = make_session_factory(db_engine)
    async with seat_switch.guard(factory, node.id, "claude"):
        # 别的员工的轮次正在换这台节点的席位：这一位等它。
        waiting = asyncio.create_task(act(db_engine, bot))
        await asyncio.sleep(0.2)
        assert not waiting.done()
        # 那一位换好了：当前席位变成 S1。
        await bring_online(
            db_session,
            node,
            {
                "claude": backend(
                    seat("default", "a@example.com"), seat(S1, "b@example.com", active=True)
                )
            },
        )
        await db_session.commit()
    assert await asyncio.wait_for(waiting, 5) == Act("healthy")
    # 等到之后发现已经换好：自己不再换一次。
    assert agent.calls == []


async def test_giving_up_on_a_stuck_seat_switch_puts_the_turn_back(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    monkeypatch.setattr(auto_switch_act, "SEAT_POLL_SECONDS", 0.05)
    monkeypatch.setattr(auto_switch_act, "SEAT_WAIT_SECONDS", 0.2)
    async with seat_switch.guard(make_session_factory(db_engine), node.id, "claude"):
        assert await act(db_engine, bot) == Act("relay")
    assert agent.calls == []


async def colleague(session: AsyncSession, bot: Bot, key: str) -> Bot:
    """和 `bot` 绑在同一个实例上的另一位员工。"""
    other = Bot(
        bot_key=key,
        platform="wecom",
        name=key,
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir=f"/data/skills/{key}",
        credentials_enc=bot.credentials_enc,
    )
    session.add(other)
    await session.flush()
    return other


async def test_employees_on_one_exhausted_account_are_spread_over_the_candidates(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    second = await colleague(db_session, bot, "second_bot")
    third = await colleague(db_session, bot, "third_bot")
    near = await other_relay(db_session, "node-2", used=(10, 5))
    far = await other_relay(db_session, "node-3", used=(30, 30))
    await db_session.commit()
    # 第一位挑用量最低的那台。
    assert await act(db_engine, bot) == Act("relay", started=True)
    # 第二位此刻看到的绑定数还没变（作业还在排队）：不跟着挤过去，去另一台。
    assert await act(db_engine, second) == Act("relay", started=True)
    # 两台各有一位要来：第三位回到用量低的那台。
    assert await act(db_engine, third) == Act("relay", started=True)
    chosen = [t.payload["target_relay_server_id"] for t in await switch_tasks(db_session)]
    assert chosen == [str(near.id), str(far.id), str(near.id)]


def _used(bot: Bot, relay_id: uuid.UUID | None, tokens: int) -> ChatLog:
    """半小时前在这个实例上用了这么多 Token 的一条对话记录。"""
    return ChatLog(
        bot_id=bot.id,
        bot_key=bot.bot_key,
        platform="wecom",
        relay_server_id=relay_id,
        chat_type="single",
        message_type="text",
        status="success",
        request_at=datetime.now(UTC) - timedelta(minutes=30),
        input_tokens=tokens,
    )


async def test_runtime_close_to_full_is_not_picked_just_because_nobody_is_heading_there(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    second = await colleague(db_session, bot, "second_bot")
    near = await other_relay(db_session, "node-2", used=(10, 5))
    await other_relay(db_session, "node-3", used=(85, 30))
    await db_session.commit()
    assert await act(db_engine, bot) == Act("relay", started=True)
    # 另一台没人要去，但它已经用了 85%：第一位预留之后这一台还是宽裕得多，第二位也来这一台。
    assert await act(db_engine, second) == Act("relay", started=True)
    chosen = [t.payload["target_relay_server_id"] for t in await switch_tasks(db_session)]
    assert chosen == [str(near.id), str(near.id)]


async def test_heavy_employee_reserves_more_of_the_target_than_light_ones(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """原账号这个窗口用到了 100%，其中八成是第一位员工用的：它换走时在目标上预留 80 个百分点，
    另外两位各 10 个。"""
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    second = await colleague(db_session, bot, "second_bot")
    third = await colleague(db_session, bot, "third_bot")
    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.five_hour_used_pct = 100
    db_session.add_all([_used(bot, relay.id, 800), _used(second, relay.id, 100)])
    db_session.add(_used(third, relay.id, 100))
    near = await other_relay(db_session, "node-2", used=(10, 5))
    far = await other_relay(db_session, "node-3", used=(30, 30))
    await db_session.commit()
    for one in (bot, second, third):
        assert await act(db_engine, one) == Act("relay", started=True)
    queued = await switch_tasks(db_session)
    assert [t.payload["auto"]["weight"] for t in queued] == [80.0, 10.0, 10.0]
    # 只数人数的话第三位会回到第一台（各有一位要来）；按用量，第一台已经预留了 80 个百分点。
    assert [t.payload["target_relay_server_id"] for t in queued] == [
        str(near.id),
        str(far.id),
        str(far.id),
    ]
    # 作业做完后，记录上带着预留量：换成后的一段时间里别的员工挑去处时仍然算数。
    await db_session.delete(queued[1])
    await db_session.delete(queued[2])
    await db_session.commit()
    await run_switch(db_engine, db_session)
    (event,) = [e for e in await events(db_session) if e.outcome == "switched"]
    assert event.detail["weight"] == 80.0
    reserved = await auto_switch_act._reserved(
        db_session,
        await auto_switch.plan_switch(db_session, second, datetime.now(UTC)),
        datetime.now(UTC),
    )
    assert reserved == {near.id: 80.0}


async def test_runtimes_on_one_account_share_what_is_reserved_there(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    second = await colleague(db_session, bot, "second_bot")
    shared = {"claude": backend(seat("default", "c@example.com", active=True))}
    first = await other_relay(db_session, "node-2", used=None, capabilities=shared)
    await other_relay(db_session, "node-3", used=None, capabilities=shared)
    await account_quota(db_session, "claude", "c@example.com", used=(10, 5))
    alone = await other_relay(db_session, "node-4", used=(30, 30))
    await db_session.commit()
    assert await act(db_engine, bot) == Act("relay", started=True)
    # node-3 没人要去，但它和 node-2 是同一个账号、共用一份额度：第二位去另一个账号。
    assert await act(db_engine, second) == Act("relay", started=True)
    chosen = [t.payload["target_relay_server_id"] for t in await switch_tasks(db_session)]
    assert chosen == [str(first.id), str(alone.id)]


async def test_manager_created_employee_does_not_spill_onto_restricted_runtimes(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots.switch_relay import SwitchError, validate_switch

    bot, _, _, _ = await scene(db_session, monkeypatch)
    team = Team(slug="other", name_zh="别的团队")
    db_session.add(team)
    await db_session.flush()
    admins = await other_relay(db_session, "admins-only", visibility="admins")
    await other_relay(db_session, "other-team", team_id=team.id)
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.role = "platform_admin"
    await db_session.commit()
    # 创建人是管理者，手动切换时这两台都能去；无人值守时都不去，只能等。
    result = await act(db_engine, bot)
    assert result.kind == "wait" and await switch_tasks(db_session) == []
    (row,) = await events(db_session)
    assert (row.outcome, row.kind) == ("waiting", None)
    # 排方案之后目标才被改成仅管理员可见：动手前的校验同样按普通成员挡下。
    await validate_switch(
        db_session, bot=bot, target=admins, model=None, actor=creator, member_ids=set()
    )
    with pytest.raises(SwitchError) as refused:
        await validate_switch(
            db_session,
            bot=bot,
            target=admins,
            model=None,
            actor=creator,
            member_ids=set(),
            unattended=True,
        )
    assert refused.value.message == "自动切换不去仅管理员可见或别的团队的运行时"


async def test_relay_candidate_is_rechecked_when_the_job_is_queued(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    await db_session.commit()
    stale = await auto_switch.plan_switch(db_session, bot, datetime.now(UTC))
    assert [c.kind for c in stale] == ["relay"]

    async def outdated(*_args: object, exhausted: bool = False, **_kw: object) -> list:
        # 排方案和动手之间隔着等锁、读额度：这里让方案停在创建人账号被停用之前。
        return [] if exhausted else list(stale)

    monkeypatch.setattr(auto_switch, "plan_switch", outdated)
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.status = "disabled"
    await db_session.commit()
    result = await act(db_engine, bot)
    assert result.kind == "wait" and await switch_tasks(db_session) == []
    skipped, final = await events(db_session)
    assert (skipped.outcome, skipped.kind) == ("skipped", "relay")
    assert skipped.error == "员工的创建人账号已停用或不存在"
    assert (final.outcome, final.kind) == ("failed", None)


async def test_runtime_without_a_reading_is_probed_through_its_active_seat(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch)
    # 没有任何额度数据的两台：一台节点没升级读不了，一台读得到。
    old = await other_relay(db_session, "node-2", used=None)
    new = await other_relay(
        db_session,
        "node-3",
        used=None,
        capabilities={"claude": backend(seat_quota_probe_v1=True)},
    )
    await db_session.commit()
    agent.quota = {"seven_day": {"used_percentage": 12.5}}
    assert await act(db_engine, bot) == Act("relay", started=True)
    assert agent.calls == [("seat-quota-probe", {"seat_id": "default"})]
    (skipped,) = await events(db_session)
    assert (skipped.outcome, skipped.target_relay_id) == ("skipped", old.id)
    assert "读不到额度" in (skipped.error or "")
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(new.id)
    # 这次决定凭的是账号已记成用完，不是撞限本身。
    assert task.payload["auto"]["hit"] is False


async def test_unattributed_limit_hit_right_after_a_seat_switch_gets_one_more_try(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), seat(S2, "c@example.com")
    )
    await account_quota(db_session, "claude", "b@example.com", used=(10, 10))
    await account_quota(db_session, "claude", "c@example.com", used=(20, 20))
    await db_session.commit()
    assert await act(db_engine, bot) == Act("seat")
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S1
    # 换之前在旧席位上开的一轮现在才撞限，驱动没报是哪个席位：先当作旧席位的，不再换一次。
    assert await act(db_engine, bot, trigger="limit_hit", hit=True) == Act("healthy")
    assert agent.operations() == ["seat-activate"]
    # 报了席位、撞限的正是现在这个席位：新账号确实用完了，接着换。
    assert await act(db_engine, bot, trigger="limit_hit", hit=True, hit_seat=S1) == Act("seat")
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S2
    # 没报席位，但这条消息已经续跑过一次（上面那种存疑只给一次）：照常当作当前席位用完。
    assert await act(db_engine, bot, trigger="limit_hit", hit=True, switches=1) == Act("seat")
    assert agent.operations() == ["seat-activate"] * 3


async def test_limit_hit_on_a_runtime_the_employee_already_left_is_not_evidence(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.exhausted_until = None
    await db_session.commit()
    moved = await act(db_engine, bot, trigger="limit_hit", hit=True, hit_relay_id=uuid.uuid4())
    assert moved == Act("healthy") and agent.calls == []
    here = await act(
        db_engine, bot, trigger="limit_hit", hit=True, hit_relay_id=relay.id, hit_seat="default"
    )
    assert here == Act("seat")


async def test_account_is_usable_again_at_the_moment_it_recovers(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    row = await db_session.get(accounts.RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None and row.exhausted_until is not None
    until = row.exhausted_until
    await db_session.commit()
    # 等额度的任务排到恢复时间再被认领：那一刻必须已经算有余量，否则会一直等下去。
    before = await act(db_engine, bot, now=until - timedelta(minutes=5))
    assert before.kind == "wait" and before.resume_at == until
    assert await act(db_engine, bot, now=until) == Act("healthy")


async def test_ensure_within_never_raises_and_never_waits_past_its_budget(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    factory = make_session_factory(db_engine)
    args = (factory, SettingsStore(factory), Cipher(MASTER))
    kw = {"bot_id": bot.id, "trigger": "pre_turn", "now": datetime.now(UTC)}

    async def boom(*_a: object, **_k: object) -> Act:
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", boom)
    assert await auto_switch_act.ensure_within(5, *args, **kw) == Act("off")
    finished: list[int] = []

    async def slow(*_a: object, **_k: object) -> Act:
        await asyncio.sleep(0.3)
        finished.append(1)
        return Act("seat")

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", slow)
    started = asyncio.get_running_loop().time()
    assert await auto_switch_act.ensure_within(0.05, *args, **kw) == Act("off")
    assert asyncio.get_running_loop().time() - started < 0.25
    # 超时不取消：换到一半的在后台做完。
    await asyncio.sleep(0.4)
    assert finished == [1]


async def act_live(db_engine: AsyncEngine, bot: Bot, **kw: object) -> Act:
    """同 `act`，但档位不走缓存：看「调用进行中档位被调低」。"""
    factory = make_session_factory(db_engine)
    values: dict = {"trigger": "pre_turn", "now": datetime.now(UTC), "session_key": "zs", **kw}
    return await ensure_capacity(
        factory, SettingsStore(factory, ttl_seconds=0), Cipher(MASTER), bot_id=bot.id, **values
    )


async def set_live_mode(session: AsyncSession, value: str) -> None:
    await session.execute(
        update(Setting).where(Setting.key == "auto_switch_mode").values(value=value)
    )
    await session.commit()


def around_validate(monkeypatch: pytest.MonkeyPatch, before: object) -> None:
    """在切换校验（取目标节点锁）之前先跑一段：`before(bot_id)`；之后照常校验。"""
    original = auto_switch_act.validate_switch

    async def wrapped(session: AsyncSession, **kwargs: object) -> str:
        await before(kwargs["bot"].id)  # type: ignore[operator, attr-defined]
        return await original(session, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(auto_switch_act, "validate_switch", wrapped)


async def test_relay_candidate_validates_before_it_locks_the_employee(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    await db_session.commit()
    seen: list[bool] = []

    async def probe_lock(bot_id: uuid.UUID) -> None:
        # 管理台是先校验（取节点锁）再锁员工：这里员工那一行必须还没被锁。
        async with make_session_factory(db_engine)() as other:
            try:
                await other.execute(
                    text("SELECT id FROM bots WHERE id = :id FOR UPDATE NOWAIT"), {"id": bot_id}
                )
                seen.append(False)
            except DBAPIError:
                seen.append(True)

    around_validate(monkeypatch, probe_lock)
    assert await act(db_engine, bot) == Act("relay", started=True)
    assert seen == [False]


async def test_database_error_on_one_candidate_moves_on_to_the_next(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2", used=(10, 5))
    far = await other_relay(db_session, "node-3", used=(30, 30))
    await db_session.commit()
    original = auto_switch_act.validate_switch
    calls: list[object] = []

    async def deadlocked(session: AsyncSession, **kwargs: object) -> str:
        calls.append(kwargs["target"])
        if len(calls) == 1:
            raise DBAPIError("SELECT 1", {}, Exception("deadlock detected"))
        return await original(session, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(auto_switch_act, "validate_switch", deadlocked)
    assert await act(db_engine, bot) == Act("relay", started=True)
    failed, *_ = await events(db_session)
    assert (failed.outcome, failed.kind, failed.error) == (
        "failed",
        "relay",
        "数据库繁忙，稍后再试",
    )
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(far.id)


async def test_mode_lowered_while_waiting_for_the_seat_guard_stops_the_switch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    monkeypatch.setattr(auto_switch_act, "SEAT_POLL_SECONDS", 0.05)
    async with seat_switch.guard(make_session_factory(db_engine), node.id, "claude"):
        waiting = asyncio.create_task(act_live(db_engine, bot))
        await asyncio.sleep(0.2)
        assert not waiting.done()
        await set_live_mode(db_session, "observe")
    assert await asyncio.wait_for(waiting, 5) == Act("off")
    assert agent.calls == [] and await events(db_session) == []


async def test_mode_lowered_before_the_job_is_queued_stops_the_switch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    await db_session.commit()

    async def lower(_bot_id: uuid.UUID) -> None:
        await set_live_mode(db_session, "observe")

    around_validate(monkeypatch, lower)
    assert await asyncio.wait_for(act_live(db_engine, bot), 10) == Act("off")
    assert await switch_tasks(db_session) == []


async def test_failure_after_the_caller_was_cancelled_is_logged_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = make_session_factory(db_engine)
    logged: list[str] = []

    class Recorder:
        def warning(self, event: str, **_kw: object) -> None:
            logged.append(event)

        info = warning

    monkeypatch.setattr(auto_switch_act, "log", Recorder())

    async def late_failure(*_a: object, **_k: object) -> Act:
        await asyncio.sleep(0.1)
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", late_failure)
    waiting = asyncio.create_task(
        auto_switch_act.ensure_within(
            5,
            factory,
            SettingsStore(factory),
            None,
            bot_id=uuid.uuid4(),
            trigger="t",
            now=datetime.now(UTC),
        )
    )
    await asyncio.sleep(0.02)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await asyncio.sleep(0.3)
    assert logged == ["auto_switch_late_failure"]


@pytest.mark.parametrize("deadline", ["past", "future"])
async def test_stuck_workspace_state_blocks_only_until_its_deadline(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, deadline: str
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    bot.workspace_state = "busy"
    bot.workspace_deadline = datetime.now(UTC) + timedelta(hours=-1 if deadline == "past" else 1)
    await db_session.commit()
    # 期限没到：有操作在进行，放回去等。期限已过：不再算在进行，但员工也不在可切换的状态，
    # 平台排不了计划：照旧处理，不记录也不等。
    result = await act(db_engine, bot)
    assert result == (Act("off") if deadline == "past" else Act("relay"))
    assert agent.calls == []
    assert await events(db_session) == []


async def test_failed_candidate_is_not_tried_again_until_the_retry_window_has_passed(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    agent.fail = AgentError("席位操作未完成")
    now = datetime.now(UTC)
    await act(db_engine, bot, now=now)
    assert agent.operations() == ["seat-activate"]
    await act(db_engine, bot, now=now + timedelta(minutes=1))
    assert agent.operations() == ["seat-activate"]
    await act(db_engine, bot, now=now + auto_switch_act.RETRY_AFTER + timedelta(minutes=1))
    assert agent.operations() == ["seat-activate"] * 2


@pytest.mark.parametrize("change", ["moved", "disabled"])
async def test_employee_changed_between_plan_and_lock_gets_no_job(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()

    async def change_employee(bot_id: uuid.UUID) -> None:
        row = await db_session.get(Bot, bot_id, populate_existing=True)
        assert row is not None
        if change == "moved":
            row.relay_server_id = spare.id
        else:
            row.enabled = False
        await db_session.commit()

    around_validate(monkeypatch, change_employee)
    result = await asyncio.wait_for(act(db_engine, bot), 10)
    assert await switch_tasks(db_session) == []
    if change == "moved":
        # 被同一位员工的另一轮换到了有余量的实例上：按现状继续，不记跳过、也不等额度。
        assert result == Act("healthy") and await events(db_session) == []
        return
    assert result.kind == "wait"
    skipped, *_ = await events(db_session)
    assert (skipped.outcome, skipped.kind) == ("skipped", "relay")


async def test_seat_that_signed_out_while_waiting_for_the_guard_is_not_activated(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    monkeypatch.setattr(auto_switch_act, "SEAT_POLL_SECONDS", 0.05)
    async with seat_switch.guard(make_session_factory(db_engine), node.id, "claude"):
        waiting = asyncio.create_task(act(db_engine, bot))
        await asyncio.sleep(0.2)
        # 排好方案之后、拿到锁之前，那个席位的登录掉了。
        await bring_online(
            db_session,
            node,
            {
                "claude": backend(
                    seat("default", "a@example.com", active=True),
                    seat(S1, "b@example.com", login="required"),
                )
            },
        )
        await db_session.commit()
    assert (await asyncio.wait_for(waiting, 5)).kind == "wait"
    assert agent.calls == []


async def test_probe_that_reads_an_exhausted_account_skips_that_candidate(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), seat(S2, "c@example.com")
    )
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seat_quota_probe_v1": True},
    }
    await db_session.commit()
    full = {"seven_day": {"used_percentage": 100, "resets_at": datetime.now(UTC) + SOON}}
    readings = iter([full, {"seven_day": {"used_percentage": 12.5}}])
    original = agent.__call__

    async def probing(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        if operation == "seat-quota-probe":
            agent.quota = next(readings)
        return await original(relay, cipher, operation, payload)

    monkeypatch.setattr(auto_switch_act, "call_agent", probing)
    monkeypatch.setattr(seat_probe, "call_agent", probing)
    assert await act(db_engine, bot) == Act("seat")
    skipped, switched = await events(db_session)
    assert (skipped.outcome, skipped.target_seat_id) == ("skipped", S1)
    assert "额度已用完" in (skipped.error or "")
    assert (switched.outcome, switched.target_seat_id) == ("switched", S2)


async def test_restricted_runtime_injected_into_the_plan_is_refused_at_queue_time(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    admins = await other_relay(db_session, "admins-only", visibility="admins")
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.role = "platform_admin"
    await db_session.commit()
    (normal,) = await auto_switch.plan_switch(db_session, bot, datetime.now(UTC))
    injected = dataclasses.replace(normal, relay_id=admins.id, node_id=admins.runtime_node_id)

    async def only_admins(*_a: object, **_k: object) -> list:
        return [injected]

    monkeypatch.setattr(auto_switch, "plan_switch", only_admins)
    result = await act(db_engine, bot)
    assert result.kind == "wait" and await switch_tasks(db_session) == []
    refused, *_ = await events(db_session)
    assert refused.error == "自动切换不去仅管理员可见或别的团队的运行时"


async def test_seat_only_employee_never_gets_a_relay_job(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    bot.auto_switch = "seat_only"
    await db_session.commit()
    result = await act(db_engine, bot)
    assert result.kind == "wait"
    assert await switch_tasks(db_session) == [] and agent.calls == []


async def test_same_model_employee_moves_to_a_runtime_with_its_model(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    # 白名单里没有员工模型的实例排不进来；有的那台照常换过去，模型不变。
    await other_relay(
        db_session, "narrow", supported_models_mode="restricted", supported_models=[], used=(0, 0)
    )
    spare = await other_relay(db_session, "node-2", used=(30, 30))
    bot.model = await served_model(db_session)
    model = bot.model
    bot.auto_switch = "same_model"
    await db_session.commit()
    assert await act(db_engine, bot, trigger="limit_hit") == Act("relay", started=True)
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(spare.id)
    done = await run_switch(db_engine, db_session)
    assert done.status == "succeeded"
    await db_session.refresh(bot)
    assert (bot.relay_server_id, bot.model) == (spare.id, model)


async def test_employee_the_platform_cannot_plan_for_carries_on_as_before(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await other_relay(db_session, "node-2")
    bot.workspace_state = "failed"
    await db_session.commit()
    assert await act(db_engine, bot) == Act("off")
    assert agent.calls == [] and await events(db_session) == []
    assert await switch_tasks(db_session) == []


@pytest.mark.parametrize("spare", [True, False])
@pytest.mark.parametrize("seats", [1, 2])
async def test_antigravity_seats_are_never_switched_automatically(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    seats: int,
    spare: bool,
) -> None:
    from coreman.core.relay.models import default_model, load_catalog

    # 员工在 node-1 / antigravity 上，当前席位的账号已知用完；两个席位时另一个席位的账号有余量。
    # 换 Antigravity 的席位要对调正在跑的对话也在用的令牌文件，所以和只有一个席位时一样：
    # 有别的实例就换过去，没有就等，从不去动节点上的席位。
    bot, relay, _ = await seed_bot(db_session)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    await set_mode(db_session, "on")
    listed = [seat("default", "g@example.com", active=True), seat(S1, "h@example.com")][:seats]
    await bring_online(db_session, node, {"antigravity": backend(*listed)})
    here = await other_relay(db_session, "node-1", "antigravity", node=node, used=None)
    recovers = datetime.now(UTC) + SOON
    await account_quota(
        db_session, "antigravity", "g@example.com", used=(40, 40), exhausted_until=recovers
    )
    await account_quota(db_session, "antigravity", "h@example.com", used=(10, 10))
    target = None
    if spare:
        target = await other_relay(
            db_session,
            "node-2",
            "antigravity",
            capabilities={"antigravity": backend(seat("default", "k@example.com", active=True))},
        )
    model = default_model("antigravity", await load_catalog(db_session))
    assert model is not None
    bot.relay_server_id, bot.model = here.id, model
    await db_session.commit()
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    monkeypatch.setattr(seat_probe, "call_agent", agent)
    result = await act(db_engine, bot)
    assert agent.calls == []
    await db_session.refresh(node)
    assert accounts.active_seat(node, "antigravity") == "default"
    if spare:
        assert target is not None
        assert result == Act("relay", started=True)
        (task,) = await switch_tasks(db_session)
        assert task.payload["target_relay_server_id"] == str(target.id)
    else:
        assert result == Act("wait", resume_at=recovers, first=True)
        assert await switch_tasks(db_session) == []


# ---- 只改绑定：目标看得到同一份工作目录、会话状态镜像在目录里 ----

PROBE = ["ping", "ping", "workspace-probe", "workspace-probe", "workspace-probe"]
STATUS = "session-mirror-status"


async def mirrored_session(session: AsyncSession, bot: Bot, key: str = "zs") -> uuid.UUID:
    """一个节点确认过做了状态镜像的会话。"""
    info = await sessions.get_or_create(
        session,
        bot_id=bot.id,
        session_key=key,
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await sessions.note_state_mirror(
        session,
        bot_id=bot.id,
        session_key=key,
        relay_session_id=info.relay_session_id,
        mirrored=True,
    )
    await session.commit()
    return info.relay_session_id


async def test_candidate_on_the_same_directory_is_rebound_on_the_spot(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    bot.model = await served_model(db_session)
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)
    sid = await mirrored_session(db_session, bot)
    plain = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="ls",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    # 手上还有一轮在跑（别的入口的任务）：只改绑定不等它。
    busy = Task(bot_id=bot.id, kind="chat", status="running", payload={})
    db_session.add(busy)
    await db_session.commit()

    assert await act(db_engine, bot, trigger="limit_hit") == Act("rebound")

    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    assert bot.workspace_state == "ready" and bot.workspace_operation_id is None
    # 没有排切换作业，没有走准备目标目录的流程；对节点只做了一次目录探测、各问了一次镜像。
    assert await switch_tasks(db_session) == [] and prepared == []
    assert probe.calls == [*PROBE, STATUS, STATUS]
    # 做过镜像的会话当场确认了，直接续用；另一个也留着，记下原生记录还在原实例上。
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None and row.relay_session_id == sid and row.inherited_from == sid
    assert row.switch_notice is None and sessions.rebound_of(row) is None
    other = await db_session.get(ChatSession, (bot.id, "ls"), populate_existing=True)
    assert other is not None and other.relay_session_id == plain.relay_session_id
    assert sessions.rebound_of(other) == sessions.Rebound(relay.id, bot.working_dir)
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome, event.kind, event.tier, event.lossy) == (
        "limit_hit",
        "switched",
        "relay",
        2,
        False,
    )
    assert (event.from_relay_id, event.target_relay_id) == (relay.id, spare.id)
    assert event.detail["rebind"] is True and event.detail["plan"][0]["rebind"] is True
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
    ).scalar_one()
    assert (audit.actor_id, audit.actor_login) == (None, "auto-switch")
    assert audit.diff["rebind"] == [None, True]
    # 换好之后当前账号有余量：再来一次什么都不做。
    assert await act(db_engine, bot) == Act("healthy")
    assert probe.calls == [*PROBE, STATUS, STATUS]


@pytest.mark.parametrize("problem", ["not-shared", "timeout"])
async def test_candidate_whose_directory_cannot_be_confirmed_gets_a_switch_job(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
    problem: str,
) -> None:
    from coreman.core.relay import node_links
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, node, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    # 记录里说两台是同一份目录，现场一探测却不是（盘被卸了、换了挂载），或者探测迟迟没有结果。
    probe = await mirror_ready(
        db_session,
        monkeypatch,
        relay,
        spare,
        found=False,
        fail=TimeoutError() if problem == "timeout" else None,
    )

    assert await act(db_engine, bot) == Act("relay", started=True)

    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id
    assert probe.calls == (PROBE if problem == "not-shared" else PROBE[:3])
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(spare.id)
    assert task.payload["auto"]["candidate"]["rebind"] is True
    # 没改成也不算失败：结论由切换作业去记。探测出不是同一份时把记录改了过来。
    assert await events(db_session) == []
    shared = await node_links.shared_with(db_session, node.id)
    assert shared == (set() if problem == "not-shared" else {spare.runtime_node_id})


@pytest.mark.parametrize("missing", ["setting", "capability", "link"])
async def test_candidate_is_queued_as_before_when_rebinding_does_not_apply(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    from coreman.core.relay import node_links
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, node, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)
    if missing == "setting":
        await db_session.execute(
            update(Setting).where(Setting.key == "session_state_mirror").values(value="off")
        )
    elif missing == "capability":
        there = await db_session.get(RuntimeNode, spare.runtime_node_id)
        assert there is not None
        there.capabilities = {"claude": backend()}
    else:
        await node_links.record(
            db_session, node.id, spare.runtime_node_id, False, datetime.now(UTC)
        )
    await db_session.commit()

    assert await act(db_engine, bot) == Act("relay", started=True)

    # 排方案时就没有标成只改绑定：不连节点，照原来的方式排切换作业。
    assert probe.calls == []
    (task,) = await switch_tasks(db_session)
    assert task.payload["auto"]["candidate"]["rebind"] is False
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id


@pytest.mark.parametrize("when", ["before-probing", "before-locking"])
async def test_rebind_stops_when_the_mode_is_lowered(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)

    async def lower(*_args: object, **_kwargs: object) -> None:
        await set_live_mode(db_session, "observe")

    if when == "before-locking":
        around_validate(monkeypatch, lower)
    else:
        # 排完方案、还没动手时档位被调低：不再去探测节点。
        original = auto_switch_act._fresh_plan

        async def plan_then_lower(*args: object, **kwargs: object) -> list:
            found = await original(*args, **kwargs)  # type: ignore[arg-type]
            await lower()
            return found

        monkeypatch.setattr(auto_switch_act, "_fresh_plan", plan_then_lower)
    assert await asyncio.wait_for(act_live(db_engine, bot), 10) == Act("off")
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id
    assert await events(db_session) == [] and await switch_tasks(db_session) == []
    assert probe.calls == ([] if when == "before-probing" else PROBE)


async def test_rebind_gives_way_to_a_switch_that_started_meanwhile(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)

    async def someone_else(bot_id: uuid.UUID) -> None:
        # 校验之后、锁员工之前，管理台给这位员工排了一个切换作业。
        async with make_session_factory(db_engine)() as other:
            other.add(Task(bot_id=bot_id, kind="relay_switch", status="queued", payload={}))
            await other.commit()

    around_validate(monkeypatch, someone_else)
    assert await asyncio.wait_for(act(db_engine, bot), 10) == Act("relay")
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id and await events(db_session) == []
    assert len(await switch_tasks(db_session)) == 1


async def test_rebind_validates_and_checks_the_directory_before_it_locks_the_employee(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)
    seen: list[tuple[bool, int]] = []

    async def probe_lock(bot_id: uuid.UUID) -> None:
        # 与管理台同一顺序：连节点、过校验（取节点锁）都在锁员工之前。
        async with make_session_factory(db_engine)() as other:
            try:
                await other.execute(
                    text("SELECT id FROM bots WHERE id = :id FOR UPDATE NOWAIT"), {"id": bot_id}
                )
                seen.append((False, len(probe.calls)))
            except DBAPIError:
                seen.append((True, len(probe.calls)))

    around_validate(monkeypatch, probe_lock)
    assert await act(db_engine, bot) == Act("rebound")
    assert seen == [(False, len(PROBE))]
    assert probe.calls == PROBE


async def test_rebind_refused_by_the_rules_is_recorded_and_the_next_candidate_is_tried(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    near = await other_relay(db_session, "node-2", used=(10, 5))
    far = await other_relay(db_session, "node-3", used=(30, 30))
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, near, far)
    original = auto_switch_act.validate_switch

    async def refuse_first(session: AsyncSession, **kwargs: object) -> str:
        if kwargs["target"].id == near.id:  # type: ignore[attr-defined]
            raise switch_relay.SwitchError(422, "目标运行时未注册或不可用")
        return await original(session, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(auto_switch_act, "validate_switch", refuse_first)
    assert await act(db_engine, bot) == Act("rebound")
    await db_session.refresh(bot)
    assert bot.relay_server_id == far.id
    failed, done = await events(db_session)
    assert (failed.outcome, failed.target_relay_id, failed.error) == (
        "failed",
        near.id,
        "目标运行时未注册或不可用",
    )
    assert (done.outcome, done.target_relay_id) == ("switched", far.id)
    assert await switch_tasks(db_session) == []


async def test_failing_to_record_the_result_does_not_undo_the_rebind(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch, "record", boom)
    assert await act(db_engine, bot) == Act("rebound")
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id and await events(db_session) == []


async def test_first_switch_between_two_nodes_goes_through_a_job_that_only_rebinds(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
) -> None:
    from sqlalchemy import delete

    from coreman.core.db.models import RuntimeNodeLink
    from coreman.core.relay import node_links
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, node, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    bot.model = await served_model(db_session)
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)
    # 这两台节点还从没探测过：排方案时不知道它们是同一份目录。
    await db_session.execute(delete(RuntimeNodeLink))
    await db_session.commit()

    assert await act(db_engine, bot) == Act("relay", started=True)
    assert probe.calls == []
    (task,) = await switch_tasks(db_session)
    assert task.payload["auto"]["candidate"]["tier"] == 3
    done = await run_switch(db_engine, db_session)

    # 作业里现场探测出是同一份目录：只改绑定，不走准备目标目录的流程。
    assert done.status == "succeeded" and done.result["rebind"] is True
    assert prepared == [] and probe.calls == PROBE
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id and bot.workspace_state == "ready"
    (event,) = await events(db_session)
    assert (event.outcome, event.target_relay_id) == ("switched", spare.id)
    assert event.detail["rebind"] is True
    # 探测的结论记了下来：下一次排方案就知道，可以当场改绑定。
    assert await node_links.shared_with(db_session, node.id) == {spare.runtime_node_id}


async def move_to(db_engine: AsyncEngine, bot_id: uuid.UUID, relay_id: uuid.UUID) -> None:
    """同一位员工的另一轮刚把它换到了 `relay_id`（另一个连接里提交）。"""
    async with make_session_factory(db_engine)() as other:
        await other.execute(update(Bot).where(Bot.id == bot_id).values(relay_server_id=relay_id))
        await other.commit()


async def test_rebind_that_finds_the_employee_already_moved_continues_where_it_is(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)

    async def winner(bot_id: uuid.UUID) -> None:
        # 现场确认之后、锁员工之前，同一位员工的另一轮已经把它改绑到了这个实例。
        await move_to(db_engine, bot_id, spare.id)

    around_validate(monkeypatch, winner)
    assert await asyncio.wait_for(act(db_engine, bot), 10) == Act("healthy")
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    # 不记跳过（不会把这个候选挡上半小时）、不排作业、不告诉使用者在等额度。
    assert await events(db_session) == [] and await switch_tasks(db_session) == []
    assert probe.calls == PROBE


async def test_employee_moved_onto_an_exhausted_account_is_handled_as_exhausted_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    full = await other_relay(db_session, "node-3", used=(100, 100))
    await db_session.commit()
    moves: list[uuid.UUID] = []

    async def winner(bot_id: uuid.UUID) -> None:
        # 只在第一次：另一轮把员工换到了一个账号也已用完的实例上。
        if not moves:
            moves.append(bot_id)
            await move_to(db_engine, bot_id, full.id)

    around_validate(monkeypatch, winner)
    assert await asyncio.wait_for(act(db_engine, bot), 10) == Act("relay", started=True)
    # 按员工此刻所在的实例（用完了）重新排了一次方案：从那里换去有余量的实例。
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(spare.id)
    assert task.payload["auto"]["origin"]["relay_id"] == str(full.id)
    # 只记真正试过的：第一次被换走的那一试什么都不记，排作业的结论由作业去记。
    assert await events(db_session) == []
    await db_session.refresh(bot)
    assert bot.relay_server_id == full.id and relay.id != full.id


async def test_unexpected_error_from_the_live_check_queues_the_candidate_as_before(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise ValueError("unexpected")

    monkeypatch.setattr(rebind, "ready", broken)
    assert await act(db_engine, bot) == Act("relay", started=True)
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(spare.id)
    assert await events(db_session) == []
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id


async def test_exhausted_unknown_quota_rebind_candidate_is_skipped_before_the_live_check(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, agent = await scene(db_session, monkeypatch)
    spare = await other_relay(
        db_session,
        "node-2",
        used=None,
        capabilities={"claude": backend(seat_quota_probe_v1=True)},
    )
    await db_session.commit()
    probe = await mirror_ready(db_session, monkeypatch, relay, spare)
    agent.quota = {"seven_day": {"used_percentage": 100, "resets_at": datetime.now(UTC) + SOON}}

    result = await act(db_engine, bot)
    assert result.kind == "wait"
    # 先读额度（便宜）：读出来已用完就不去探测目录、不问镜像。
    assert agent.operations() == ["seat-quota-probe"] and probe.calls == []
    skipped, *_ = await events(db_session)
    assert (skipped.outcome, skipped.target_relay_id) == ("skipped", spare.id)
    assert "额度已用完" in (skipped.error or "")
    assert skipped.detail["plan"][0]["rebind"] is True


async def test_rebind_whose_conditions_changed_under_the_lock_falls_back_to_a_job(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)

    async def changed(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(auto_switch_act, "rebind_bound", changed)
    assert await act(db_engine, bot) == Act("relay", started=True)
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(spare.id)
    assert await events(db_session) == []
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id


async def test_database_error_while_rebinding_fails_that_candidate_and_tries_the_next(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    near = await other_relay(db_session, "node-2", used=(10, 5))
    far = await other_relay(db_session, "node-3", used=(30, 30))
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, near, far)
    original = auto_switch_act.rebind_bound

    async def busy_first(session: AsyncSession, **kwargs: object) -> object:
        if kwargs["target"].id == near.id:  # type: ignore[attr-defined]
            raise DBAPIError("UPDATE bots", {}, Exception("lock timeout"))
        return await original(session, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(auto_switch_act, "rebind_bound", busy_first)
    assert await act(db_engine, bot) == Act("rebound")
    failed, done = await events(db_session)
    assert (failed.outcome, failed.target_relay_id, failed.error) == (
        "failed",
        near.id,
        "数据库繁忙，稍后再试",
    )
    assert (done.outcome, done.target_relay_id) == ("switched", far.id)
    await db_session.refresh(bot)
    assert bot.relay_server_id == far.id


async def test_live_check_that_says_no_does_not_read_the_quota_a_second_time(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, agent = await scene(db_session, monkeypatch)
    spare = await other_relay(
        db_session,
        "node-2",
        used=None,
        capabilities={"claude": backend(seat_quota_probe_v1=True)},
    )
    await db_session.commit()
    # 探测出来不是同一份目录：照原来的方式给同一个候选排作业。
    await mirror_ready(db_session, monkeypatch, relay, spare, found=False)
    agent.quota = {"seven_day": {"used_percentage": 10, "resets_at": datetime.now(UTC) + SOON}}

    assert await act(db_engine, bot) == Act("relay", started=True)
    # 额度只读了一次（读一次可能要几十秒）；作业照常排上。
    assert agent.operations() == ["seat-quota-probe"]
    (task,) = await switch_tasks(db_session)
    assert task.payload["target_relay_server_id"] == str(spare.id)
    assert task.payload["auto"]["candidate"]["needs_probe"] is True


async def test_seat_switch_that_finds_the_employee_already_moved_continues_where_it_is(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    original = auto_switch_act._fresh_plan
    calls: list[int] = []

    async def then_moved(session: AsyncSession, bot_row: Bot, now: datetime) -> list:
        found = await original(session, bot_row, now)
        calls.append(1)
        if len(calls) == 2:
            # 拿到席位锁、重排方案之后，同一位员工的另一轮已经把它换到了别的实例。
            await move_to(db_engine, bot_row.id, spare.id)
        return found

    monkeypatch.setattr(auto_switch_act, "_fresh_plan", then_moved)
    assert await asyncio.wait_for(act(db_engine, bot), 10) == Act("healthy")
    # 不记跳过（不会把那个席位挡上半小时）、不换席位、不排作业。
    assert await events(db_session) == [] and agent.operations() == []
    assert await switch_tasks(db_session) == []


async def test_rebinding_on_the_spot_wakes_the_employees_other_parked_messages(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    prepared: list[dict],
) -> None:
    from tests.integration.auto_switch_helpers import mirror_ready
    from tests.integration.evacuate_helpers import due, parked

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    bot.model = await served_model(db_session)
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)
    waiting = await parked(db_session, bot)
    later = await parked(db_session, bot, waiting=False)

    assert await act(db_engine, bot, trigger="limit_hit") == Act("rebound")

    # 换到了有余量的账号：等额度的那条不用等到原定时间；本来就定在以后的不动。
    assert await due(db_session, waiting)
    assert not await due(db_session, later)
