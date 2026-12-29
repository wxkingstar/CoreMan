"""一轮对话撞了额度之后：哪些轮次不自动续跑、切换卡片只推荐哪些运行时。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch_act, switch_relay
from coreman.core.bots.auto_switch import card_target, plan_switch
from coreman.core.bus import tasks
from coreman.core.chat import bot_collaboration, interactions
from coreman.core.cloud_proxy import confirm as cloud_confirm
from coreman.core.db.models import (
    Bot,
    OutboxItem,
    RelayServer,
    RuntimeAccount,
    RuntimeNode,
    Task,
    Team,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_docs import resume as doc_resume
from coreman.core.i18n.messages import msg
from coreman.core.relay import accounts, seat_probe
from coreman.core.settings_store import SettingsStore
from coreman.core.systems_catalog import confirm as systems_confirm
from coreman.runtime.worker.credential_resume import CredentialResumeHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_alert_sources as alerts
from tests.integration import test_api_tasks as api_tasks
from tests.integration import test_human_collaboration as colleagues
from tests.integration.auto_switch_helpers import (
    SeatAgent,
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.test_bot_collaboration import receipt
from tests.integration.test_bot_collaboration import setup as collaboration
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.test_credential_resume import _submitted
from tests.integration.test_rate_limit_switch import _creator_identity
from tests.integration.test_work_task_execution import _run as run_work_turn
from tests.integration.test_work_task_stuck import _started
from tests.integration.worker_helpers import build_ctx, seed_bot

SPARE = "aaaaaaaaaaaa"
LIMIT = "You've hit your limit · resets 3pm"


@pytest.fixture(autouse=True)
def _no_file_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)


async def spare_seat(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, bot: Bot
) -> tuple[RuntimeNode, SeatAgent]:
    """自动切换开着，员工那台节点上还有一个有余量的席位：普通消息撞限后会换过去接着跑。"""
    relay = await session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    listed = [seat("default", "a@example.com", active=True), seat(SPARE, "b@example.com")]
    await bring_online(session, node, {"claude": backend(*listed)})
    await account_quota(session, "claude", "a@example.com", used=(40, 40))
    await account_quota(session, "claude", "b@example.com")
    await set_mode(session, "on")
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    monkeypatch.setattr(seat_probe, "call_agent", agent)
    return node, agent


async def continued(session: AsyncSession, origin: Task) -> Task | None:
    return await session.scalar(
        select(Task)
        .where(Task.dedupe_key == f"auto-continue:{origin.id}")
        .execution_options(populate_existing=True)
    )


async def failed_for_quota(session: AsyncSession, task_id: int) -> str:
    """这一轮按额度用完失败收尾；返回它的回复。"""
    done = await session.get(Task, task_id, populate_existing=True)
    assert done is not None and (done.status, done.error_code) == ("failed", "rate_limited")
    return str((await stream_of(session, task_id)).final_text)


# ---- 哪些轮次不自动续跑 ----


async def test_a_plain_message_is_continued_after_the_switch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对照：同样的运行时、同样撞限，普通的一条消息会换席位再排一轮。"""
    bot, _, _ = await seed_bot(db_session)
    node, agent = await spare_seat(db_session, monkeypatch, bot)
    turn = await chat_task(db_session, bot, "跑一下报表")
    await run(db_engine, turn, FakeRelay("rate_limit"))
    assert await failed_for_quota(db_session, turn.id) == msg("auto_switch_continuing")
    assert await continued(db_session, turn) is not None
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == SPARE and agent.calls


@pytest.mark.parametrize(
    "mark",
    [
        pytest.param(
            {systems_confirm.RESULT_KEY: "1 项已执行：成功"}, id="after-a-confirmed-write"
        ),
        pytest.param({cloud_confirm.RESULT_KEY: "已执行"}, id="after-a-confirmed-cloud-write"),
        pytest.param({doc_resume.CONFIRM_RESULT_KEY: "已写入"}, id="after-a-confirmed-document"),
        pytest.param({doc_resume.PAYLOAD_KEY: True}, id="after-authorizing"),
    ],
)
async def test_a_turn_resumed_after_a_confirmation_is_not_run_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mark: dict
) -> None:
    """再排一遍会把已经做过的动作当成还没做：按失败收尾，说明额度用完。"""
    bot, _, _ = await seed_bot(db_session)
    _, agent = await spare_seat(db_session, monkeypatch, bot)
    turn = await chat_task(db_session, bot, "接着做")
    turn.payload = {**turn.payload, **mark}
    await db_session.commit()
    await run(db_engine, turn, FakeRelay("rate_limit"))
    said = await failed_for_quota(db_session, turn.id)
    assert msg("quota_exhausted") in said and msg("auto_switch_continuing") not in said
    assert await continued(db_session, turn) is None and agent.calls == []


async def _alert_turn(session: AsyncSession) -> tuple[Bot, Task]:
    """告警机器人发的消息引出的一轮。"""
    bot, _, _ = await alerts.setup(session)
    turn = await alerts.alert(session, bot, "m1", "告警名称: x")
    turn.status = "running"
    await session.commit()
    return bot, turn


async def _api_turn(session: AsyncSession) -> tuple[Bot, Task]:
    """外部程序用个人令牌发起的一轮。"""
    bot, owner, minted = await api_tasks._setup(session)
    row, _ = await api_tasks._create(session, minted, owner)
    await api_tasks._trigger_sent(session, row)
    return bot, await api_tasks._claim(session)


@pytest.mark.parametrize("start", [_alert_turn, _api_turn], ids=["alert", "api"])
async def test_a_turn_no_person_sent_is_not_run_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, start: Any
) -> None:
    """告警排查、外部程序发起的：不换席位，也不另排一轮。"""
    bot, turn = await start(db_session)
    _, agent = await spare_seat(db_session, monkeypatch, bot)
    relay = FakeRelay("rate_limit")
    await run(db_engine, turn, relay)
    assert len(relay.requests) == 1
    await failed_for_quota(db_session, turn.id)
    assert await continued(db_session, turn) is None and agent.calls == []


async def test_a_turn_resumed_by_a_colleague_is_not_run_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """向同事求助、同事答复之后接着做的那一轮。"""
    bot, asker, helper, _, task = await colleagues.setup(db_session)
    row = await colleagues.register(db_session, task, asker, helper)
    await colleagues.handoff(db_session, db_engine, task, row)
    await tasks.finish(db_session, task.id, status="succeeded")
    await db_session.commit()
    reply = await colleagues.inbound_task(
        db_session,
        bot,
        "口径=在库-锁定",
        sender="expert-id",
        chat_type="group",
        chat_id="group",
        parent="om_ask",
    )
    await run(db_engine, reply, FakeRelay("normal"))
    await db_session.refresh(row)
    turn = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert turn is not None and turn.id == row.resume_task_id
    _, agent = await spare_seat(db_session, monkeypatch, bot)
    relay = FakeRelay("rate_limit")
    await run(db_engine, turn, relay)
    assert len(relay.requests) == 1
    await failed_for_quota(db_session, turn.id)
    assert await continued(db_session, turn) is None and agent.calls == []


async def test_a_credential_resume_is_not_run_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _, resume = await _submitted(db_session)
    _, agent = await spare_seat(db_session, monkeypatch, bot)
    relay = FakeRelay("rate_limit")
    ctx = build_ctx(db_engine, resume, relay_client_factory=lambda _r: relay.client())
    await CredentialResumeHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    assert len(relay.requests) == 1
    said = await failed_for_quota(db_session, resume.id)
    assert msg("quota_exhausted") in said and msg("auto_switch_continuing") not in said
    assert await continued(db_session, resume) is None and agent.calls == []


async def test_a_collaboration_turn_is_not_run_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """求助方拿到反馈后汇总的那一轮：按失败收尾，不再另排一轮。"""
    a, b, _, route, task, row = await collaboration(db_session)
    now = datetime.now(UTC)
    for bot, union, mid, parent in ((b, "ua", "ask", None), (a, "ub", "reply", "ask")):
        row.response = "库存 73" if parent else None
        await bot_collaboration.send_message(db_session, row, route, response=bool(parent))
        item = await db_session.get(
            OutboxItem, row.response_outbox_id if parent else row.request_outbox_id
        )
        assert item is not None
        item.payload, item.status = {**item.payload, "_feishu_message_id": mid}, "sent"
        await receipt(db_session, bot, mid=mid, union=union, parent=parent, message_type="post")
        await db_session.flush()
        assert await bot_collaboration.tick(db_session, now) == 1
    summary = await db_session.get(Task, row.resume_task_id)
    helper = await db_session.get(Task, row.helper_task_id)
    assert summary is not None and helper is not None
    for done in (task, helper):
        done.status = "succeeded"
    summary.status, summary.claimed_by = "claimed", "worker-test"
    await db_session.commit()
    _, agent = await spare_seat(db_session, monkeypatch, a)
    relay = FakeRelay("rate_limit")
    await run(db_engine, summary, relay)
    assert len(relay.requests) == 1
    await failed_for_quota(db_session, summary.id)
    assert await continued(db_session, summary) is None and agent.calls == []


async def test_a_task_turn_is_only_resumed_by_the_task_itself(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """任务会话撞限由任务自己等额度接着做；再排一轮续跑会把同一件事做两遍。"""
    bot, row, *_ = await _started(db_session)
    await spare_seat(db_session, monkeypatch, bot)
    done, _ = await run_work_turn(db_engine, db_session, monkeypatch, LIMIT)
    assert done.error_code == "rate_limited" and done.session_key == f"work:{row.code}"
    await db_session.refresh(row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "retry"
    assert await continued(db_session, done) is None


# ---- 切换卡片推荐谁 ----


@pytest.mark.parametrize(
    ("provider", "used", "offered"),
    [
        pytest.param("claude", (10, 5), True, id="same-ai-with-room"),
        pytest.param("codex", (10, 5), False, id="another-ai"),
        pytest.param("claude", None, False, id="room-unknown"),
    ],
)
async def test_the_card_only_offers_the_same_ai_with_known_room(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    provider: str,
    used: tuple[float, float] | None,
    offered: bool,
) -> None:
    """只有另一种 AI、或不知道空不空的运行时可去：不发卡片，免得点了才发现换了模型或那边也满了。"""
    bot, relay, _ = await seed_bot(db_session)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    await bring_online(db_session, node, {"claude": backend()})
    spare = await other_relay(db_session, "node-2", provider, used=used)
    await set_mode(db_session, "off")
    user = await _creator_identity(db_session, bot)
    # 它确实排得进方案，只是卡片不推荐。
    plan = await plan_switch(db_session, bot, datetime.now(UTC), setting="on", actor=user)
    assert [c.relay_id for c in plan] == [spare.id]
    turn = await chat_task(db_session, bot, "跑一下报表")
    await run(db_engine, turn, FakeRelay("rate_limit"))
    stream = await stream_of(db_session, turn.id)
    card = await interactions.get_open(
        db_session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
    )
    assert (stream.pending_card is not None, card is not None) == (offered, offered)
    if card is not None:
        assert card.state["target_relay_id"] == str(spare.id)


@pytest.mark.parametrize("closed", ["other-team", "managers-only"])
async def test_the_card_only_offers_what_the_clicker_may_use(
    db_session: AsyncSession, closed: str
) -> None:
    """别的团队的、只给管理员看的运行时不推荐给普通成员；管理员触发的照样推荐。"""
    bot, relay, _ = await seed_bot(db_session)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    await bring_online(db_session, node, {"claude": backend()})
    team = Team(slug="other", name_zh="别的团队")
    member = User(login_name="member", display_name="成员")
    manager = User(login_name="manager", display_name="管理员", role="platform_admin")
    db_session.add_all([team, member, manager])
    await db_session.flush()
    limits = {"team_id": team.id} if closed == "other-team" else {"visibility": "admins"}
    spare = await other_relay(db_session, "node-2", **limits)
    await db_session.commit()
    now = datetime.now(UTC) + timedelta(seconds=1)
    assert await card_target(db_session, bot, member, now) is None
    target = await card_target(db_session, bot, manager, now)
    assert target is not None and target.id == spare.id


async def test_external_model_never_waits_for_or_switches_the_subscription_seat(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外部供应商的模型与节点的订阅账号无关：账号用完、网关限流都不换席位。"""
    bot, _, _ = await seed_bot(db_session)
    _, agent = await spare_seat(db_session, monkeypatch, bot)
    spent = await db_session.get(RuntimeAccount, ("claude", "a@example.com"))
    assert spent is not None
    spent.exhausted_until = datetime.now(UTC) + timedelta(hours=3)
    bot.model = "opencode/ext/gw/m1"
    await db_session.commit()
    for trigger, hit in (("pre_turn", False), ("limit_hit", True)):
        act = await auto_switch_act.ensure_capacity(
            make_session_factory(db_engine),
            SettingsStore(make_session_factory(db_engine)),
            None,
            bot_id=bot.id,
            trigger=trigger,
            now=datetime.now(UTC),
            hit=hit,
        )
        assert act.kind == "off"
    assert agent.calls == []
