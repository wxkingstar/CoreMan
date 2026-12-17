import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch, switch_relay
from coreman.core.bus import instances, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import interactions, sessions
from coreman.core.chat.rate_limit import quota_table
from coreman.core.db.models import (
    AuditLog,
    Bot,
    BotMember,
    InboundEvent,
    InteractionState,
    OutboxItem,
    RelayServer,
    RuntimeNode,
    Task,
    Team,
    User,
    UserIdentity,
)
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.chat.finalize import quota_exhausted_text
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.fakes import fake_relay
from tests.fakes.fake_relay import FakeRelay
from tests.fakes.runtime_node import attach_node
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import build_ctx, seed_bot


@pytest.fixture(autouse=True)
def _skip_memory_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    """这里只看限流切换流程；实例都挂在节点上，记忆迁移另有 test_memory_transfer 覆盖，不连节点。"""

    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)


async def _second_relay(session: AsyncSession, *, pct7=Decimal("5")) -> RelayServer:  # type: ignore[no-untyped-def]
    r = RelayServer(name="r-idle", model_provider="claude")
    r.rate_limit_7d_used_pct = pct7
    r.rate_limit_5h_used_pct = Decimal("10")
    r.rate_limit_probed_at = datetime.now(UTC)
    session.add(r)
    node = await attach_node(session, r)
    # 推荐目标只挑在线的节点。
    node.heartbeat_at = datetime.now(UTC)
    await session.commit()
    return r


async def _creator_identity(session: AsyncSession, bot: Bot, platform_user_id: str = "zs") -> User:
    creator = await session.get(User, bot.created_by)
    assert creator
    session.add(
        UserIdentity(user_id=creator.id, platform="wecom", platform_user_id=platform_user_id)
    )
    await session.commit()
    return creator


async def test_rate_limited_reply_gets_table_and_offer_for_admin(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("100"), Decimal("80")
    relay.rate_limit_probed_at = datetime.now(UTC)
    idle = await _second_relay(db_session)
    await _creator_identity(db_session, bot)
    fake = FakeRelay("rate_limit")
    t = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, t, fake)
    s = await stream_of(db_session, t.id)
    assert "**📊 服务器额度总览**" in s.final_text and "| sales_bot" not in s.final_text
    # 给人看的是「节点名 / 类型」，不是实例内部名。
    assert "| node-1 / claude ⭐ |" in s.final_text and "| r-idle / claude |" in s.final_text
    st = await interactions.get_open(
        db_session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
    )
    assert (
        st is not None
        and st.task_id_prefix
        and st.task_id_prefix.startswith("ratelimit_switch@sales_bot@zs@")
    )
    assert st.expires_at and st.expires_at - datetime.now(UTC) < timedelta(minutes=31)
    assert (
        st.state["target_relay_id"] == str(idle.id)
        and st.state["current_name"] == "node-1 / claude"
        and st.state["target_name"] == "r-idle / claude"
        and st.state["target_pct_7d"] == 5.0
    )
    card = s.pending_card
    assert (
        card
        and card["checkbox"]["question_key"] == "ratelimit_switch_choice"
        and card["task_id"] == f"{st.task_id_prefix}@0"
    )
    assert card["main_title"]["desc"].endswith("（7天使用率 5%）？")
    # 正文那一句是给人看的说明（有权限的人写的是「可以切换」），运行时的英文原文不出现。
    assert msg("quota_exhausted") + msg("quota_exhausted_next_admin") in s.final_text
    assert "hit your limit" not in s.final_text
    # 没有切换权限的人：额度表、卡片、状态都没有。
    t2 = await chat_task(db_session, bot, "再跑", sender="nobody")
    await run(db_engine, t2, fake)
    s2 = await stream_of(db_session, t2.id)
    assert "服务器额度总览" not in s2.final_text and s2.pending_card is None
    assert len((await db_session.execute(select(InteractionState))).scalars().all()) == 1


async def test_codex_rate_limit_offers_codex_target(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    relay.model_provider = "codex"
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("100"), Decimal("80")
    relay.rate_limit_probed_at = datetime.now(UTC)
    idle = await _second_relay(db_session)
    idle.model_provider = "codex"
    await db_session.commit()
    await _creator_identity(db_session, bot)
    t = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, t, FakeRelay("codex_rate_limit"))
    s = await stream_of(db_session, t.id)
    assert "**📊 服务器额度总览**" in s.final_text and "| r-idle / codex |" in s.final_text
    st = await interactions.get_open(
        db_session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
    )
    assert st is not None and st.state["target_relay_id"] == str(idle.id)
    assert s.pending_card is not None
    await db_session.refresh(relay)
    assert relay.model_health is not None
    assert relay.model_health["status"] == "down"
    assert relay.model_health["error_code"] == "quota_limited"
    assert relay.last_model_failure == relay.model_health


async def test_warning_without_limit_and_no_candidate(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("91"), Decimal("10")
    relay.rate_limit_probed_at = datetime.now(UTC)
    await db_session.commit()
    await _creator_identity(db_session, bot)
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, FakeRelay("normal"))
    s = await stream_of(db_session, t.id)
    assert "⚠️ **额度提醒**：本运行时 5 小时额度已用 91%" in s.final_text
    assert "后重置" in s.final_text
    assert s.final_text.endswith(msg("done_suffix"))  # 额度提醒插在 ✅ 之前，✅ 仍在末尾
    t2 = await chat_task(db_session, bot, "撞限")
    await run(db_engine, t2, FakeRelay("rate_limit"))  # 没有可切换的候选：表有、卡无
    s2 = await stream_of(db_session, t2.id)
    assert "📊 服务器额度总览" in s2.final_text and s2.pending_card is None
    assert (await db_session.execute(select(InteractionState))).scalars().all() == []


async def test_signed_out_runtime_is_neither_listed_nor_offered(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """节点报告没登录的实例：额度是旧值、切过去也用不了，额度表不列、切换卡不推荐。"""
    bot, relay, _ = await seed_bot(db_session)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("100"), Decimal("80")
    relay.rate_limit_probed_at = datetime.now(UTC)
    idle = await _second_relay(db_session)
    node = await db_session.get(RuntimeNode, idle.runtime_node_id)
    assert node is not None
    node.capabilities = {"claude": {"installed": True, "login": "required"}}
    await db_session.commit()
    await _creator_identity(db_session, bot)
    t = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, t, FakeRelay("rate_limit"))
    s = await stream_of(db_session, t.id)
    assert "| node-1 / claude ⭐ |" in s.final_text and "r-idle" not in s.final_text
    assert s.pending_card is None


async def test_quota_returned_with_the_reply_is_saved_before_the_warning(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    stale = datetime.now(UTC) - timedelta(hours=2)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("91"), Decimal("10")
    relay.rate_limit_probed_at = stale
    await db_session.commit()
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, FakeRelay("quota"))
    s = await stream_of(db_session, t.id)
    # 预警读的是本轮带回的 42.5%，旧的 91% 不再触发提醒。
    assert "额度提醒" not in s.final_text
    await db_session.refresh(relay)
    assert relay.rate_limit_5h_used_pct == Decimal("42.5")
    assert relay.rate_limit_7d_used_pct == Decimal("6")
    assert relay.rate_limit_5h_resets_at == datetime.fromtimestamp(1792394400, UTC)
    assert relay.rate_limit_probed_at and relay.rate_limit_probed_at > stale
    assert relay.quota_observation["windows"]["five_hour"]["observed_at"] == (
        "2026-10-19T02:27:37+00:00"
    )

    # 格式不对的额度丢弃，不影响这一轮，也不改库。
    t2 = await chat_task(db_session, bot, "再来")
    await run(db_engine, t2, FakeRelay("quota_malformed"))
    s2 = await stream_of(db_session, t2.id)
    assert "好的" in s2.final_text
    await db_session.refresh(relay)
    assert relay.rate_limit_5h_used_pct == Decimal("42.5")


async def test_reaper_wins_before_rate_limit_finalization_without_orphan_offer(
    db_engine, db_session
):
    bot, _, _ = await seed_bot(db_session)
    await _second_relay(db_session)
    await _creator_identity(db_session, bot)
    task = await chat_task(db_session, bot, "撞限后被收尾")
    fake = FakeRelay("rate_limit")

    class ReapedBeforeFinalize(ChatTaskHandler):
        async def _finalize(self, ctx, pre, out):
            async with ctx.session_factory() as session:
                await tasks.finish(session, ctx.task.id, status="failed", error_code="worker_lost")
                await session.commit()
            await super()._finalize(ctx, pre, out)

    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await ReapedBeforeFinalize().run(ctx)
    await ctx.chat_logs.drain(5)
    assert (await db_session.execute(select(InteractionState))).scalars().all() == []
    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []


async def _switch_task(
    session: AsyncSession, bot: Bot, st: InteractionState, *, user_id, target_id
):  # type: ignore[no-untyped-def]
    ev = InboundEvent(
        bot_id=bot.id,
        platform="wecom",
        platform_msg_id=f"e-{uuid.uuid4()}",
        kind="card_action",
        chat_type="single",
        chat_id="zs",
        sender_platform_user_id="zs",
        payload={},
        reply_context={
            "gateway_instance": "gw",
            "req_id": "r",
            "chat_type": "single",
            "chat_id": "zs",
        },
    )
    session.add(ev)
    await session.flush()
    t = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot.id,
            kind="relay_switch",
            lane="fast",
            payload={
                "state_id": str(st.id),
                "bot_key": bot.bot_key,
                "platform_user_id": "zs",
                "user_id": str(user_id) if user_id else None,
                "chat_id": "zs",
                "chat_type": "single",
                "target_relay_server_id": str(target_id),
                "current_name": "r1",
                "target_name": "r-idle",
            },
            session_key="zs",
            inbound_event_id=ev.id,
            dedupe_key=f"relay_switch:{st.id}",
        ),
    )
    await session.commit()
    assert t
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    claimed = await tasks.claim(session, lane="fast", instance_id="worker-test")
    await session.commit()
    assert claimed
    return claimed


async def test_relay_switch_handler_switches_and_notifies(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session, model="claude-sonnet-5-5")
    idle = await _second_relay(db_session)
    creator = await _creator_identity(db_session, bot)
    before = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=creator.id,
    )
    st = await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind="relay_switch",
        scope_key=interactions.choice_scope(bot.id, "zs"),
        state={
            "idx": 0,
            "platform_user_id": "zs",
            "user_id": str(creator.id),
            "current_relay_id": str(relay.id),
            "current_name": "r1",
            "target_relay_id": str(idle.id),
            "target_name": "r-idle",
            "target_pct_7d": 5.0,
            "chat_id": "zs",
            "chat_type": "single",
        },
        task_id_prefix="ratelimit_switch@sales_bot@zs@1",
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    await interactions.set_status(db_session, st.id, "submitted")
    await db_session.commit()
    t = await _switch_task(db_session, bot, st, user_id=creator.id, target_id=idle.id)
    await RelaySwitchHandler().run(build_ctx(db_engine, t))
    await db_session.refresh(bot)
    assert bot.relay_server_id == idle.id and bot.model == "claude-sonnet-5-5"
    # 会话文件没能带过去（测试里节点不在线）：会话键保留，换新会话并记下原会话，首轮续上。
    (row,) = await sessions.list_for_bot(db_session, bot.id)
    await db_session.refresh(row)
    assert row.relay_session_id != before.relay_session_id
    assert row.inherited_from == before.relay_session_id
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
    ).scalar_one()
    assert audit.actor_id == creator.id
    items = (await db_session.execute(select(OutboxItem))).scalars().all()
    assert items[-1].payload["markdown"] == msg(
        "relay_switch_ok",
        current="r1",
        target="r-idle",
        detail=msg("relay_switch_detail", model="claude-sonnet-5-5"),
        context=msg("relay_switch_context_partial", n=1),
    )
    assert (await db_session.execute(select(InteractionState))).scalars().all() == []
    row = await tasks.get(db_session, t.id)
    assert row and row.status == "succeeded"


async def test_receipt_says_context_was_kept_when_the_native_session_moved(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _ = await seed_bot(db_session, model="claude-sonnet-5-5")
    idle = await _second_relay(db_session)
    creator = await _creator_identity(db_session, bot)
    before = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=creator.id,
    )

    async def moved(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, {before.relay_session_id}

    monkeypatch.setattr(switch_relay, "prepare_switch", moved)
    st = await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind="relay_switch",
        scope_key=interactions.choice_scope(bot.id, "zs"),
        state={
            "idx": 0,
            "platform_user_id": "zs",
            "user_id": str(creator.id),
            "current_relay_id": str(relay.id),
            "current_name": "r1",
            "target_relay_id": str(idle.id),
            "target_name": "r-idle",
            "target_pct_7d": 5.0,
            "chat_id": "zs",
            "chat_type": "single",
        },
        task_id_prefix="ratelimit_switch@sales_bot@zs@1",
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    await interactions.set_status(db_session, st.id, "submitted")
    await db_session.commit()
    t = await _switch_task(db_session, bot, st, user_id=creator.id, target_id=idle.id)
    await RelaySwitchHandler().run(build_ctx(db_engine, t))
    (row,) = await sessions.list_for_bot(db_session, bot.id)
    await db_session.refresh(row)
    assert row.relay_session_id == before.relay_session_id
    items = (await db_session.execute(select(OutboxItem))).scalars().all()
    text = items[-1].payload["markdown"]
    assert msg("relay_switch_context_kept") in text
    assert "没能原样带过去" not in text


async def test_relay_switch_handler_reports_policy_failure(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    idle = await _second_relay(db_session)
    # 别的团队的私有实例。team_id 有外键，必须落一行真团队（原计划里的随机 UUID 进不了库）。
    other_team = Team(slug="other", name_zh="别的团队")
    db_session.add(other_team)
    await db_session.flush()
    idle.team_id = other_team.id
    member = User(login_name="m", display_name="m")
    db_session.add(member)
    await db_session.flush()
    db_session.add(BotMember(bot_id=bot.id, user_id=member.id))
    db_session.add(UserIdentity(user_id=member.id, platform="wecom", platform_user_id="zs"))
    await db_session.commit()
    st = await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind="relay_switch",
        scope_key=interactions.choice_scope(bot.id, "zs"),
        state={
            "idx": 0,
            "platform_user_id": "zs",
            "user_id": str(member.id),
            "current_relay_id": str(relay.id),
            "current_name": "r1",
            "target_relay_id": str(idle.id),
            "target_name": "r-idle",
            "target_pct_7d": 5.0,
            "chat_id": "zs",
            "chat_type": "single",
        },
        task_id_prefix="ratelimit_switch@sales_bot@zs@2",
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    await db_session.commit()
    t = await _switch_task(db_session, bot, st, user_id=member.id, target_id=idle.id)
    await RelaySwitchHandler().run(build_ctx(db_engine, t))
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id
    items = (await db_session.execute(select(OutboxItem))).scalars().all()
    assert items[-1].payload["markdown"] == msg(
        "relay_switch_failed",
        current="r1",
        target="r-idle",
        detail="目标运行时不属于本团队或公共池",
    )
    assert quota_table([relay], current_id=relay.id, now=datetime.now(UTC))


async def test_rate_limited_turn_is_recorded_as_failed_not_as_an_answer(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import ChatLog, Task

    bot, relay, _ = await seed_bot(db_session)
    fake = FakeRelay("rate_limit")
    t = await chat_task(db_session, bot, "跑一下", sender="nobody")
    await run(db_engine, t, fake)
    task = await db_session.get(Task, t.id, populate_existing=True)
    assert task is not None and task.status == "failed" and task.error_code == "rate_limited"
    log = await db_session.scalar(select(ChatLog).where(ChatLog.bot_id == bot.id))
    assert log is not None and log.status == "error" and log.error_code == "rate_limited"
    s = await stream_of(db_session, t.id)
    # 不配「✅ 回复已生成」。
    assert msg("done_suffix") not in s.final_text


async def test_answer_quoting_the_limit_phrase_stays_successful(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import Task

    # 一份讲额度告示的正常回答：前面引用了那句话，后面还有大段别的内容。
    text = (
        "额度用完时会看到 You've hit your limit · resets 3pm 这句话。" + "后面是正常的说明。" * 80
    )
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "quotes_limit",
        lambda: [fake_relay._text(text), fake_relay.FINISH, fake_relay.DONE],
    )
    bot, relay, _ = await seed_bot(db_session)
    t = await chat_task(db_session, bot, "讲讲额度告示", sender="nobody")
    await run(db_engine, t, FakeRelay("quotes_limit"))
    task = await db_session.get(Task, t.id, populate_existing=True)
    assert task is not None and task.status == "succeeded" and task.error_code is None


async def test_rate_limited_turn_marks_the_seat_account_exhausted(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import RuntimeAccount

    bot, relay, _ = await seed_bot(db_session)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        "claude": {"installed": True, "login": "ready", "account": "Seat@Example.com"}
    }
    await db_session.commit()
    t = await chat_task(db_session, bot, "先正常跑一轮", sender="nobody")
    await run(db_engine, t, FakeRelay("normal"))
    row = await db_session.get(RuntimeAccount, ("claude", "seat@example.com"))
    assert row is None or row.exhausted_until is None
    before = datetime.now(UTC)
    t = await chat_task(db_session, bot, "跑一下", sender="nobody")
    await run(db_engine, t, FakeRelay("rate_limit"))
    row = await db_session.get(
        RuntimeAccount, ("claude", "seat@example.com"), populate_existing=True
    )
    assert row is not None and row.last_limit_hit_at is not None
    assert row.last_limit_hit_at >= before
    # 没有哪个窗口到 90%：半小时后再试。
    assert row.exhausted_until is not None
    assert timedelta(minutes=29) < row.exhausted_until - before < timedelta(minutes=31)


async def test_failing_limit_hit_hook_does_not_fail_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import Task
    from coreman.core.relay import accounts

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    # 钩子里的账号加锁出错：只记日志，这一轮照常收尾。
    monkeypatch.setattr(accounts, "lock", boom)
    bot, _, _ = await seed_bot(db_session)
    t = await chat_task(db_session, bot, "跑一下", sender="nobody")
    await run(db_engine, t, FakeRelay("rate_limit"))
    task = await db_session.get(Task, t.id, populate_existing=True)
    assert task is not None and task.status == "failed" and task.error_code == "rate_limited"


async def _offered_target(session: AsyncSession, bot: Bot) -> str | None:
    st = await interactions.get_open(
        session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
    )
    return st.state["target_relay_id"] if st is not None else None


async def test_offer_skips_targets_that_are_full_offline_or_on_the_same_account(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        "claude": {"installed": True, "login": "ready", "account": "a@example.com"}
    }
    soon = datetime.now(UTC) + timedelta(hours=2)
    # 7 天用得最少，但 5 小时窗口已经满了：切过去马上再撞限。
    full = await _second_relay(db_session, pct7=Decimal("1"))
    full.name = "r-full"
    full.rate_limit_5h_used_pct, full.rate_limit_5h_resets_at = Decimal("100"), soon
    # 节点不在线。
    offline = await _second_relay(db_session, pct7=Decimal("2"))
    offline.name = "r-offline"
    offline_node = await db_session.get(RuntimeNode, offline.runtime_node_id)
    assert offline_node is not None
    offline_node.heartbeat_at = None
    # 登录的是同一个账号：这一轮撞限后账号已记为用完，实例列上的数还是旧的。
    twin = await _second_relay(db_session, pct7=Decimal("3"))
    twin.name = "r-twin"
    twin_node = await db_session.get(RuntimeNode, twin.runtime_node_id)
    assert twin_node is not None
    twin_node.capabilities = {
        "claude": {"installed": True, "login": "ready", "account": "A@Example.com"}
    }
    good = await _second_relay(db_session, pct7=Decimal("60"))
    good.name = "r-good"
    await db_session.commit()
    await _creator_identity(db_session, bot)
    t = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, t, FakeRelay("rate_limit"))
    assert await _offered_target(db_session, bot) == str(good.id)
    s = await stream_of(db_session, t.id)
    assert s.pending_card is not None


async def test_offer_is_not_limited_by_the_bots_auto_switch_setting(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    # 卡片是人来点的：员工把自动切换设成「关」或「只换席位」，卡片照旧推荐。
    bot, _, _ = await seed_bot(db_session)
    bot.auto_switch = "off"
    idle = await _second_relay(db_session)
    await _creator_identity(db_session, bot)
    t = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, t, FakeRelay("rate_limit"))
    assert await _offered_target(db_session, bot) == str(idle.id)


async def test_offer_only_names_a_target_the_speaker_may_switch_to(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    # 方案按创建人的身份排，卡片上的切换却按点卡片的人执行：他换不过去的不推荐。
    bot, _, _ = await seed_bot(db_session)
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.role = "platform_admin"
    hidden = await _second_relay(db_session, pct7=Decimal("1"))
    hidden.name, hidden.visibility = "r-admins", "admins"
    member = User(login_name="m", display_name="m")
    db_session.add(member)
    await db_session.flush()
    db_session.add(BotMember(bot_id=bot.id, user_id=member.id))
    db_session.add(UserIdentity(user_id=member.id, platform="wecom", platform_user_id="zs"))
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, t, FakeRelay("rate_limit"))
    assert await _offered_target(db_session, bot) is None
    open_one = await _second_relay(db_session, pct7=Decimal("50"))
    t = await chat_task(db_session, bot, "再跑一下")
    await run(db_engine, t, FakeRelay("rate_limit"))
    assert await _offered_target(db_session, bot) == str(open_one.id)


async def test_failing_card_target_does_not_fail_the_reply(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def boom(*args: object, **kwargs: object) -> None:
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch, "card_target", boom)
    bot, _, _ = await seed_bot(db_session)
    await _second_relay(db_session)
    await _creator_identity(db_session, bot)
    t = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, t, FakeRelay("rate_limit"))
    assert calls
    task = await db_session.get(Task, t.id, populate_existing=True)
    assert task is not None and task.status == "failed" and task.error_code == "rate_limited"
    s = await stream_of(db_session, t.id)
    assert "**📊 服务器额度总览**" in s.final_text
    assert s.pending_card is None
    assert await _offered_target(db_session, bot) is None


async def test_offer_goes_to_an_active_manager_when_the_creator_is_disabled(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.status = "disabled"
    manager = User(login_name="mgr", display_name="mgr", role="ai_committee")
    db_session.add(manager)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=manager.id, platform="wecom", platform_user_id="zs"))
    good = await _second_relay(db_session)
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, t, FakeRelay("rate_limit"))
    assert await _offered_target(db_session, bot) == str(good.id)


async def test_offer_names_a_target_visible_to_the_speaker_but_not_the_creator(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.role = "member"
    manager = User(login_name="mgr", display_name="mgr", role="platform_admin")
    db_session.add(manager)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=manager.id, platform="wecom", platform_user_id="zs"))
    only_admins = await _second_relay(db_session)
    only_admins.visibility = "admins"
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, t, FakeRelay("rate_limit"))
    assert await _offered_target(db_session, bot) == str(only_admins.id)


NOW = datetime(2026, 12, 4, 6, 0, tzinfo=UTC)
# 洛杉矶 02:30 = UTC 10:30，离 NOW 还有 4 小时 30 分。
ZONED_NOTICE = "You've hit your 5-hour limit · resets 2:30am (America/Los_Angeles)"
RELATIVE_NOTICE = "[codex error] You’ve hit your usage limit. Try again in 2 hours 13 minutes."


def test_quota_exhausted_text_says_what_happened_when_it_recovers_and_what_to_do() -> None:
    from coreman.core.chat import liveness

    at = datetime(2026, 12, 4, 10, 30, tzinfo=UTC)
    # 飞书按看的人的时区显示时刻；告示之前已经写出的正文照留，告示本身不留。
    text = quota_exhausted_text(
        f"已写入 3 条记录\n{ZONED_NOTICE}", NOW, locale="zh", platform="feishu", can_switch=False
    )
    assert text == (
        "已写入 3 条记录\n\n"
        + msg("quota_exhausted_at", time=liveness.clock(at, NOW))
        + msg("quota_exhausted_next")
    )
    assert "hit your" not in text
    # 其余平台写还有多久。
    text = quota_exhausted_text(ZONED_NOTICE, NOW, locale="zh", platform="wecom", can_switch=False)
    assert text == msg("quota_exhausted_in", duration="4h30m") + msg("quota_exhausted_next")
    text = quota_exhausted_text(
        RELATIVE_NOTICE, NOW, locale="ja", platform="wecom", can_switch=False
    )
    assert text == msg("quota_exhausted_in", "ja", duration="2h13m") + msg(
        "quota_exhausted_next", "ja"
    )
    # 有切换权限的人：同一句说明，后半句写的是可以切换。
    text = quota_exhausted_text(ZONED_NOTICE, NOW, locale="zh", platform="wecom", can_switch=True)
    assert text == msg("quota_exhausted_in", duration="4h30m") + msg("quota_exhausted_next_admin")


@pytest.mark.parametrize(
    "notice",
    [
        # 没写时区：节点本地时间是哪个时区平台不知道。
        "You've hit your limit · resets 3pm",
        "[codex error] You’ve hit your usage limit. Try again at 3:00 PM.",
        # 没写时间。
        "You've hit your weekly limit · resets Monday",
        "[opencode error] Free usage limit reached.",
    ],
)
def test_quota_exhausted_text_leaves_the_time_out_when_the_notice_does_not_pin_it_down(
    notice: str,
) -> None:
    for platform in ("feishu", "wecom"):
        text = quota_exhausted_text(notice, NOW, locale="zh", platform=platform, can_switch=False)
        assert text == msg("quota_exhausted") + msg("quota_exhausted_next")


def test_quota_exhausted_text_drops_the_error_line_that_follows_the_notice() -> None:
    # 没拿到确认终态的一轮：告示后面还接着一句「连接出现错误」，一并换掉。
    trailer = msg("relay_error", relay="node-1 / claude")
    text = quota_exhausted_text(
        f"半截\n{ZONED_NOTICE}\n\n{trailer}",
        NOW,
        locale="zh",
        platform="wecom",
        can_switch=False,
    )
    assert text == "半截\n\n" + msg("quota_exhausted_in", duration="4h30m") + msg(
        "quota_exhausted_next"
    )


async def test_member_who_cannot_switch_gets_plain_words_and_every_judgement_stays(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有切换权限的人收到的是一句自己语言的说明：没有运行时的英文原文、额度表和切换卡。
    读终稿做的判断（限流识别与错误码、席位记为用完、自动切换的观测、对话记录）和以前一样。"""
    from coreman.core.db.models import AutoSwitchEvent, ChatLog, RuntimeAccount

    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "partial_then_limit",
        lambda: [
            fake_relay._text("已写入 3 条记录"),
            fake_relay._text(f"\n\n{RELATIVE_NOTICE}"),
            fake_relay.FINISH,
            fake_relay.DONE,
        ],
    )
    bot, relay, _ = await seed_bot(db_session)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("100"), Decimal("80")
    relay.rate_limit_probed_at = datetime.now(UTC)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        "claude": {"installed": True, "login": "ready", "account": "seat@example.com"}
    }
    # 有可以切过去的实例，也不给没权限的人看表、发卡。
    await _second_relay(db_session)
    before = datetime.now(UTC)
    t = await chat_task(db_session, bot, "跑一下", sender="nobody")
    await run(db_engine, t, FakeRelay("partial_then_limit"))

    s = await stream_of(db_session, t.id)
    said = msg("quota_exhausted_in", duration="2h13m") + msg("quota_exhausted_next")
    assert s.final_text is not None and s.final_text.endswith(f"已写入 3 条记录\n\n{said}")
    assert "hit your usage limit" not in s.final_text and "codex error" not in s.final_text
    assert "服务器额度总览" not in s.final_text and "| node-1" not in s.final_text
    assert s.pending_card is None
    assert (await db_session.execute(select(InteractionState))).scalars().all() == []

    # 限流照样认得出：任务与对话记录按失败收尾，错误码、错误说明不变。
    task = await db_session.get(Task, t.id, populate_existing=True)
    assert task is not None
    assert (task.status, task.error_code, task.error_message) == (
        "failed",
        "rate_limited",
        "运行时额度用完",
    )
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == t.id))
    assert log is not None
    assert (log.status, log.error_code, log.error_message) == (
        "error",
        "rate_limited",
        "运行时额度用完",
    )
    # 运行时的原话留在对话记录里，供排查。
    assert log.response_content is not None
    assert "已写入 3 条记录" in log.response_content and RELATIVE_NOTICE in log.response_content
    assert "服务器额度总览" not in log.response_content
    # 这一轮所用席位的账号记为用完。
    account = await db_session.get(RuntimeAccount, ("claude", "seat@example.com"))
    assert account is not None and account.last_limit_hit_at is not None
    assert account.last_limit_hit_at >= before
    # 自动切换（默认「只记录」）照样记下这一次撞限。
    (event,) = (await db_session.execute(select(AutoSwitchEvent))).scalars().all()
    assert (event.bot_id, event.trigger, event.mode, event.outcome) == (
        bot.id,
        "limit_hit",
        "observe",
        "observed",
    )


async def test_error_reply_carrying_the_notice_is_reworded_and_still_counts_as_limited(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 驱动按出错回传的额度告示（不是按正文）：同样认作限流，同样换成给人看的说明。
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "limit_as_error",
        lambda: [
            fake_relay._chunk(
                {"role": "assistant", "content": f"\n\n{RELATIVE_NOTICE}"}, error=True
            ),
            fake_relay._chunk({"role": "", "content": ""}, finish="stop", error=True),
            fake_relay.DONE,
        ],
    )
    bot, _, _ = await seed_bot(db_session)
    t = await chat_task(db_session, bot, "跑一下", sender="nobody")
    await run(db_engine, t, FakeRelay("limit_as_error"))
    task = await db_session.get(Task, t.id, populate_existing=True)
    assert task is not None and task.status == "failed" and task.error_code == "rate_limited"
    s = await stream_of(db_session, t.id)
    assert s.final_text is not None and s.final_text.endswith(
        msg("quota_exhausted_in", duration="2h13m") + msg("quota_exhausted_next")
    )
    assert "hit your usage limit" not in s.final_text and "服务器额度总览" not in s.final_text


async def test_time_is_left_out_of_the_reply_when_the_notice_has_no_timezone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    t = await chat_task(db_session, bot, "跑一下", sender="nobody")
    await run(db_engine, t, FakeRelay("rate_limit"))  # resets 3pm，没写时区
    s = await stream_of(db_session, t.id)
    assert s.final_text is not None and s.final_text.endswith(
        msg("quota_exhausted") + msg("quota_exhausted_next")
    )
    assert "hit your limit" not in s.final_text and "3pm" not in s.final_text


async def test_admin_reply_keeps_the_table_and_card_and_the_record_keeps_the_notice(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import ChatLog

    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "limit_in",
        lambda: [fake_relay._text(RELATIVE_NOTICE), fake_relay.FINISH, fake_relay.DONE],
    )
    bot, relay, _ = await seed_bot(db_session)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("100"), Decimal("80")
    relay.rate_limit_probed_at = datetime.now(UTC)
    idle = await _second_relay(db_session)
    await _creator_identity(db_session, bot)
    t = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, t, FakeRelay("limit_in"))
    s = await stream_of(db_session, t.id)
    said = msg("quota_exhausted_in", duration="2h13m") + msg("quota_exhausted_next_admin")
    assert s.final_text is not None
    # 说明在前，额度表接在后面；切换卡照发。
    assert said + msg("rl_quota_title") in s.final_text
    assert "| node-1 / claude ⭐ |" in s.final_text and "| r-idle / claude |" in s.final_text
    assert "hit your usage limit" not in s.final_text
    assert s.pending_card is not None
    assert await _offered_target(db_session, bot) == str(idle.id)
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == t.id))
    assert log is not None and log.response_content is not None
    assert RELATIVE_NOTICE in log.response_content
