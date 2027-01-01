import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import ENV_AAD
from coreman.core.bus import instances, tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    ChatLog,
    CronRun,
    ModelProvider,
    OutboxItem,
    RelayProviderBinding,
    RelayServer,
    RuntimeNode,
    Task,
    User,
    UserReached,
)
from coreman.core.db.session import make_session_factory
from coreman.core.relay.custom_providers import encrypt_api_key
from coreman.runtime.scheduler.cron import recover_runs, run_tick
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.fakes.fake_relay import SCENARIOS, FakeRelay, _text
from tests.integration.test_cron_scheduler import job
from tests.integration.worker_helpers import MASTER, build_ctx


async def claim(session: AsyncSession) -> Task:
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    task = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    assert task is not None
    return task


async def test_development_mode_run_starts_without_a_worktree(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """定时任务多数只读代码：不预先建 worktree，要改代码时再建。"""
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    bot = await db_session.get(Bot, row.bot_id)
    assert bot is not None
    bot.dev_mode = True
    await db_session.commit()
    await run_tick(make_session_factory(db_engine), now)
    fake = FakeRelay("normal")
    ctx = build_ctx(
        db_engine, await claim(db_session), relay_client_factory=lambda _: fake.client()
    )
    await CronRunHandler().run(ctx)
    [body] = fake.requests
    assert body["worktree"] is True and body["worktree_on_demand"] is True
    prompt = body["messages"][0]["content"]
    assert prompt.index("# Development Mode") < prompt.index("# Code in Scheduled Runs")


async def test_cron_fresh_identity_atomic_log_and_delivery(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    factory = make_session_factory(db_engine)
    await run_tick(factory, now)
    task = await claim(db_session)
    # 排队后编辑不影响已触发任务。
    await db_session.refresh(row)
    row.prompt = "changed-after-enqueue"
    await db_session.commit()
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "success" and run.reply == "你好，世界\n\n。"
    assert run.prompt == "请生成日报" and run.input_tokens == 100
    assert len(fake.requests) == 1
    env = fake.requests[0]["env_vars"]
    assert env["COREMAN_USER_LOGIN"] == "creator" and env["COREMAN_CHAT_TYPE"] == "cron"
    system_prompt = fake.requests[0]["messages"][0]["content"]
    assert "# Scheduled Run Constraints" in system_prompt
    records = (await db_session.scalars(select(ChatLog))).all()
    assert len(records) == 1 and records[0].chat_type == "cron"
    assert await db_session.scalar(select(UserReached)) is None
    item = await db_session.scalar(select(OutboxItem))
    assert item is not None and item.status == "pending"
    pushed = item.payload["markdown"]
    from coreman.core.i18n.messages import msg

    # 推送带任务名/机器人/耗时的头与「定时推送」尾，存档的 reply 仍是原文。
    assert pushed.startswith(f"**{run.job_name}**\n> 机器人：销售 | 耗时：")
    assert run.reply in pushed and pushed.endswith(msg("cron_push_footer"))
    assert run.delivery["outbox_ids"] == [item.id] and "fallback_user_id" not in run.delivery
    await db_session.refresh(row)
    assert row.running_task_id is None
    await CronRunHandler().run(ctx)
    assert len((await db_session.scalars(select(OutboxItem))).all()) == 1


async def test_oversized_result_is_truncated_and_still_delivered(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch
) -> None:
    from coreman.core.i18n.messages import msg
    from coreman.runtime.worker import cron_handler

    monkeypatch.setattr(cron_handler, "RESULT_MAX_CHARS", 3)
    now = datetime.now(UTC)
    await job(db_session, now, target_chats=["test-group"])
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    notice = msg("cron_result_truncated", limit=3)
    assert run is not None and run.status == "success" and run.error_message is None
    assert run.reply == "你好，" + notice
    item = await db_session.scalar(select(OutboxItem))
    assert item is not None and run.reply in item.payload["markdown"]
    assert (await tasks.get(db_session, task.id)).status == "succeeded"  # type: ignore[union-attr]


async def test_precheck_failures_and_skip_do_not_call_model(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    row = await job(
        db_session,
        now,
        precheck_script='def should_trigger(ctx):\n return {"trigger": False, "reason": "quiet"}',
    )
    factory = make_session_factory(db_engine)
    await run_tick(factory, now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "skipped"
    assert not fake.requests and await db_session.scalar(select(OutboxItem)) is None
    await db_session.refresh(row)
    row.precheck_script = 'import os\ndef should_trigger(ctx):\n return {"trigger": True}'
    row.next_run_at = now + timedelta(minutes=1)
    await db_session.commit()
    await run_tick(factory, now + timedelta(minutes=1))
    task = await claim(db_session)
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun).order_by(CronRun.id.desc()))
    assert run is not None and run.status == "failed_precheck"
    assert not fake.requests


async def test_disabled_actor_and_lost_worker_recovery(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    factory = make_session_factory(db_engine)
    await run_tick(factory, now)
    task = await claim(db_session)
    actor = await db_session.get(User, row.created_by)
    actor.status = "disabled"
    await db_session.commit()
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    assert not fake.requests
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "failed"
    actor.status = "active"
    await db_session.refresh(row)
    row.next_run_at = now + timedelta(minutes=1)
    await db_session.commit()
    await run_tick(factory, now + timedelta(minutes=1))
    task = await claim(db_session)
    await tasks.finish(db_session, task.id, status="failed", error_code="worker_lost")
    await db_session.commit()
    # run_tick 不抢先清除尚未恢复的关联。
    await run_tick(factory, now + timedelta(minutes=2))
    counts = await asyncio.gather(
        recover_runs(factory, now, ctx.cipher), recover_runs(factory, now, ctx.cipher)
    )
    assert sum(counts) == 1
    runs = (await db_session.scalars(select(CronRun).order_by(CronRun.id))).all()
    await db_session.refresh(runs[-1])
    # 上一次失败刚报过，紧接着的这次只记录（提醒的内容见 test_cron_run_outcomes）。
    assert runs[-1].status == "failed" and runs[-1].delivery == {"quiet": "repeated_failure"}
    assert len((await db_session.scalars(select(ChatLog))).all()) == 2


async def test_cancelled_cron_never_starts_model(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    await job(db_session, now)
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    await tasks.request_cancel(db_session, task.id, "cron_cancelled")
    await db_session.commit()
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    assert not fake.requests
    await db_session.refresh(task)
    assert task.status == "cancelled"


async def test_private_delivery_revalidates_identity(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.chat.reachability import private_target_valid

    now = datetime.now(UTC)
    row = await job(db_session, now)
    row.target_users = [row.created_by]
    db_session.add(
        UserReached(bot_id=row.bot_id, user_id=row.created_by, platform_chat_id="private-chat")
    )
    await db_session.commit()
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    item = await db_session.scalar(select(OutboxItem))
    assert item.target["recipient_user_id"] == str(row.created_by)
    assert await private_target_valid(db_session, item)
    actor = await db_session.get(User, row.created_by)
    actor.status = "disabled"
    await db_session.commit()
    assert not await private_target_valid(db_session, item)


async def test_result_without_any_target_falls_back_to_creator(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now)
    db_session.add(
        UserReached(bot_id=row.bot_id, user_id=row.created_by, platform_chat_id="creator-chat")
    )
    await db_session.commit()
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "success"
    # 一个接收人、群、邮箱、webhook 都没配：跑成功的结果不能静默无人收，兜底私聊给创建者。
    assert run.delivery["fallback_user_id"] == str(row.created_by)
    item = await db_session.scalar(select(OutboxItem))
    assert item is not None and item.target["chat_id"] == "creator-chat"
    assert item.target["recipient_user_id"] == str(row.created_by)
    assert run.reply is not None and run.reply in item.payload["markdown"]


async def test_long_precheck_does_not_stall_heartbeats(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    import time as _time

    from coreman.core.cron import precheck

    beats = [0]
    during: list[int] = []

    def slow(script, ctx, timeout_seconds=30, *, stop=None):  # type: ignore[no-untyped-def]
        start = beats[0]
        _time.sleep(0.8)  # 纯 CPU/阻塞：放在事件循环上会让下面的心跳一次都写不进去
        during.append(beats[0] - start)
        return precheck.PrecheckResult(False, reason="slow")

    monkeypatch.setattr(precheck, "run_precheck", slow)
    now = datetime.now(UTC)
    await job(db_session, now, precheck_script="def should_trigger(ctx):\n pass")
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())

    async def beating() -> None:
        while True:
            await ctx.heartbeat()
            beats[0] += 1
            await asyncio.sleep(0.1)

    beat = asyncio.create_task(beating())
    await asyncio.sleep(0)
    try:
        await CronRunHandler().run(ctx)
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "skipped" and not fake.requests
    # 只数预检阻塞的那 0.8 秒：堵在事件循环上恰好是 0，慢机器上整轮跳几次不作数。
    assert during and during[0] >= 2


async def test_cron_relay_error_without_finish_keeps_reason(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    await job(db_session, now, target_chats=["test-group"])
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("relay_error_no_finish")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "failed"
    assert run.error_message is not None and run.error_message.startswith("x_relay_error: ")
    assert "codex produced no output" in run.error_message
    row = await db_session.get(Task, task.id, populate_existing=True)
    assert row is not None and row.error_code == "x_relay_error"
    log = await db_session.scalar(select(ChatLog))
    assert log is not None and log.error_code == "x_relay_error"
    item = await db_session.scalar(select(OutboxItem))
    assert item is not None and "codex produced no output" in item.payload["markdown"]
    # 失败推送与成功推送同一套标记：任务名、机器人、原因；不带「定时推送」尾巴。
    assert item.payload["markdown"].startswith("**定时任务执行失败**\n> 任务：")
    assert "> 机器人：销售\n> 原因：x_relay_error" not in item.payload["markdown"]
    assert "> 原因：[codex error]" in item.payload["markdown"]


async def test_cron_handler_leaves_periodic_heartbeats_to_the_service(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    await job(db_session, now)
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("slow", chunk_delay=0.05)
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    calls = 0
    original = ctx.heartbeat

    async def counting() -> None:
        nonlocal calls
        calls += 1
        await original()

    ctx.heartbeat = counting  # type: ignore[method-assign]
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "success"
    # 只剩外部调用前那一次显式收取取消；周期心跳由 WorkerService 统一写。
    assert calls == 1


@pytest.mark.parametrize("skip", [False, True])
async def test_once_worker_finish_and_repeated_handler_do_not_run_again(
    db_engine, db_session, skip
):
    now = datetime.now(UTC)
    row = await job(
        db_session,
        now,
        schedule_kind="once",
        run_at=now,
        target_chats=["test-group"],
        precheck_script='def should_trigger(ctx):\n return {"trigger": False}' if skip else None,
    )
    factory = make_session_factory(db_engine)
    await run_tick(factory, now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    await db_session.refresh(row)
    assert row.last_status == ("skipped" if skip else "success")
    assert not row.enabled and row.consumed_at is not None
    await CronRunHandler().run(ctx)
    assert await run_tick(factory, now + timedelta(days=366)) == 0
    assert len(fake.requests) == (0 if skip else 1)
    assert len((await db_session.scalars(select(OutboxItem))).all()) == (0 if skip else 1)


@pytest.mark.usefixtures("assistant_master")
async def test_cron_never_dispatches_for_an_assistant(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from tests.integration.assistant_helpers import into_assistant

    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    bot = await db_session.get(Bot, row.bot_id)
    owner = await db_session.get(User, bot.created_by)
    bot.platform = "feishu"
    await into_assistant(db_session, bot, owner)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "failed" and run.error_message == "ApiError"
    assert fake.requests == []


async def test_rate_limit_notice_fails_the_run_instead_of_being_pushed_as_the_result(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    await job(db_session, now, target_chats=["test-group"])
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("rate_limit")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "failed"
    assert (run.error_message or "").startswith("rate_limited")
    item = await db_session.scalar(select(OutboxItem))
    assert item is not None
    pushed = item.payload["markdown"]
    assert "运行时额度用完" in pushed and "hit your limit" not in pushed


async def test_rate_limited_run_marks_the_seat_account_exhausted(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import RelayServer, RuntimeAccount, RuntimeNode

    now = datetime.now(UTC)
    await job(db_session, now, target_chats=["test-group"])
    relay = await db_session.scalar(select(RelayServer))
    assert relay is not None
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        relay.model_provider: {"installed": True, "login": "ready", "account": "cron@example.com"}
    }
    await db_session.commit()
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("rate_limit")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    row = await db_session.get(RuntimeAccount, (relay.model_provider, "cron@example.com"))
    assert row is not None and row.last_limit_hit_at is not None
    assert row.exhausted_until is not None and row.exhausted_until > now


SPARE = "aaaaaaaaaaaa"


async def _home(  # type: ignore[no-untyped-def]
    session: AsyncSession, bot: Bot, mode: str, *, exhausted: bool = True, spare: bool = False
):
    """员工所在节点上线，当前席位的账号是 a@example.com（`exhausted` 时已知用完，两小时后恢复），
    并设好全平台自动切换的档位。`spare` 时节点上另有一个有余量的席位。返回节点。"""
    from coreman.core.db.models import RelayServer, RuntimeNode
    from tests.integration.auto_switch_helpers import (
        account_quota,
        backend,
        bring_online,
        seat,
        set_mode,
    )

    relay = await session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    listed = [seat("default", "a@example.com", active=True)]
    if spare:
        listed.append(seat(SPARE, "b@example.com"))
        await account_quota(session, "claude", "b@example.com")
    await bring_online(session, node, {"claude": backend(*listed)})
    await account_quota(
        session,
        "claude",
        "a@example.com",
        used=(40, 40),
        exhausted_until=datetime.now(UTC) + timedelta(hours=2) if exhausted else None,
    )
    await set_mode(session, mode)
    return node, listed


async def test_cron_run_waits_for_quota_instead_of_failing_when_auto_switch_is_on(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import AutoSwitchEvent, RuntimeAccount

    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    bot = await db_session.get(Bot, row.bot_id)
    assert bot is not None
    await _home(db_session, bot, "on")
    factory = make_session_factory(db_engine)
    await run_tick(factory, now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    # 没有在用完的账号上执行：放回队列等到预计恢复的时间，执行记录还是进行中。
    assert fake.requests == []
    waiting = await db_session.get(Task, task.id, populate_existing=True)
    assert waiting is not None and waiting.status == "queued"
    assert timedelta(minutes=115) < waiting.run_after - now < timedelta(minutes=125)
    assert waiting.payload["quota_wait_since"]
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None and run.status == "running"
    assert (await db_session.scalars(select(OutboxItem))).all() == []
    # 等什么、等到什么时候，和对话轮次一样记在自动切换记录里。
    event = await db_session.scalar(select(AutoSwitchEvent))
    assert event is not None
    assert (event.bot_id, event.trigger, event.outcome) == (bot.id, "pre_turn", "waiting")
    assert event.resume_at is not None and event.from_account == "a@example.com"
    # 等待期间到点的下一次按「上一次还在执行」跳过：恢复后只补跑这一次。
    assert await run_tick(factory, now + timedelta(minutes=1)) == 0
    assert await run_tick(factory, now + timedelta(minutes=2)) == 0
    assert len((await db_session.scalars(select(Task))).all()) == 1
    # 等额度期间到点的几次不逐次记「跳过」：执行记录只有这一次。
    runs = (await db_session.scalars(select(CronRun))).all()
    assert [r.task_id for r in runs] == [task.id]
    clock = await db_session.get(type(row), row.id, populate_existing=True)
    assert clock is not None and clock.next_run_at > now + timedelta(minutes=2)
    account = await db_session.get(RuntimeAccount, ("claude", "a@example.com"))
    assert account is not None
    account.exhausted_until = None
    waiting.status, waiting.claimed_by = "claimed", "worker-test"
    await db_session.commit()
    await CronRunHandler().run(
        build_ctx(db_engine, waiting, relay_client_factory=lambda _: fake.client())
    )
    assert len(fake.requests) == 1
    await db_session.refresh(run)
    assert run.status == "success"


async def test_cron_run_is_not_held_back_when_auto_switch_only_observes(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unexpected(*_args: object) -> bool:
        raise AssertionError("档位不是「开」时不该为自动切换查库")

    monkeypatch.setattr(CronRunHandler, "_will_run", unexpected)
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    bot = await db_session.get(Bot, row.bot_id)
    assert bot is not None
    await _home(db_session, bot, "observe")
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    assert len(fake.requests) == 1
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None and run.status == "success"


async def _limit_hit_run(  # type: ignore[no-untyped-def]
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch, mode: str
):
    """一次执行到一半撞限的定时任务；节点上另有一个有余量的席位。返回（员工，假节点，执行记录）。"""
    from coreman.core.bots import auto_switch_act
    from tests.integration.auto_switch_helpers import SeatAgent

    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    bot = await db_session.get(Bot, row.bot_id)
    assert bot is not None
    _, listed = await _home(db_session, bot, mode, exhausted=False, spare=True)
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("rate_limit")
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None
    return bot, agent, run


async def test_cron_limit_hit_switches_the_seat_for_whoever_comes_next_when_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import AutoSwitchEvent

    bot, agent, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "on")
    # 这次执行照旧按失败收尾，不重跑；但席位当场换掉，下一次执行不会再撞。
    assert run.status == "failed" and (run.error_message or "").startswith("rate_limited")
    assert agent.calls == [("seat-activate", {"seat_id": SPARE})]
    event = await db_session.scalar(select(AutoSwitchEvent))
    assert event is not None
    assert (event.bot_id, event.trigger, event.mode, event.outcome, event.kind) == (
        bot.id,
        "limit_hit",
        "on",
        "switched",
        "seat",
    )
    assert (event.from_seat_id, event.target_seat_id) == ("default", SPARE)


async def test_cron_limit_hit_is_recorded_when_auto_switch_only_observes(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import AutoSwitchEvent

    bot, agent, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "observe")
    assert run.status == "failed" and agent.calls == []
    event = await db_session.scalar(select(AutoSwitchEvent))
    assert event is not None
    assert (event.trigger, event.mode, event.outcome) == ("limit_hit", "observe", "observed")
    assert (event.kind, event.target_seat_id) == ("seat", SPARE)


async def test_cron_limit_hit_records_nothing_when_auto_switch_is_off(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import AutoSwitchEvent

    _, agent, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "off")
    assert run.status == "failed" and agent.calls == []
    assert (await db_session.scalars(select(AutoSwitchEvent))).all() == []


async def test_cron_run_finishes_normally_when_the_switch_after_a_limit_hit_fails(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import auto_switch_act

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", boom)
    _, _, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "on")
    assert run.status == "failed" and (run.error_message or "").startswith("rate_limited")
    item = await db_session.scalar(select(OutboxItem))
    assert item is not None and "运行时额度用完" in item.payload["markdown"]


async def test_cron_limit_hit_is_blamed_on_the_seat_the_run_started_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import auto_switch_act
    from coreman.core.db.models import AutoSwitchEvent, RuntimeAccount, RuntimeNode
    from tests.integration.auto_switch_helpers import SeatAgent, backend, seat

    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    bot = await db_session.get(Bot, row.bot_id)
    assert bot is not None
    node, listed = await _home(db_session, bot, "on", exhausted=False, spare=True)
    node_id = node.id
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    factory = make_session_factory(db_engine)
    original = CronRunHandler._consume

    async def consume_after_seat_change(self, ctx, gen, bot):  # type: ignore[no-untyped-def]
        # 执行开始之后、撞限之前，别的轮次把这台节点的席位换走了。
        async with factory() as session:
            changed = await session.get(RuntimeNode, node_id)
            assert changed is not None
            changed.capabilities = {
                "claude": backend(
                    seat("default", "a@example.com"), seat(SPARE, "b@example.com", active=True)
                )
            }
            await session.commit()
        return await original(self, ctx, gen, bot)

    monkeypatch.setattr(CronRunHandler, "_consume", consume_after_seat_change)
    await run_tick(factory, now)
    task = await claim(db_session)
    fake = FakeRelay("rate_limit")
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    # 用完的是开始执行时的那个席位的账号，不是现在的当前席位。
    old = await db_session.get(RuntimeAccount, ("claude", "a@example.com"), populate_existing=True)
    new = await db_session.get(RuntimeAccount, ("claude", "b@example.com"), populate_existing=True)
    assert old is not None and old.exhausted_until is not None
    assert new is not None and new.exhausted_until is None
    # 当前席位的账号有余量：不再换一次。
    assert agent.calls == []
    assert (await db_session.scalars(select(AutoSwitchEvent))).all() == []


async def _claimed(  # type: ignore[no-untyped-def]
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    mode: str = "on",
    *,
    payload: dict | None = None,
    spare: bool = True,
):
    """一条已认领的定时任务；员工当前席位的账号已知用完（`spare` 时节点上另有有余量的席位），
    节点上的操作记在返回的 SeatAgent 里。返回（任务，SeatAgent）。"""
    from coreman.core.bots import auto_switch_act
    from tests.integration.auto_switch_helpers import SeatAgent

    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    bot = await db_session.get(Bot, row.bot_id)
    assert bot is not None
    _, listed = await _home(db_session, bot, mode, spare=spare)
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    if payload:
        task.payload = {**task.payload, **payload}
        await db_session.commit()
    return task, agent


async def _run_claimed(db_engine: AsyncEngine, task: Task) -> FakeRelay:
    fake = FakeRelay("normal")
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    return fake


async def _events(db_session: AsyncSession) -> list:  # type: ignore[type-arg]
    from coreman.core.db.models import AutoSwitchEvent

    return list((await db_session.scalars(select(AutoSwitchEvent))).all())


@pytest.mark.parametrize("key", ["human_collaboration_id", "approval_external_id"])
async def test_resumed_cron_run_is_never_held_back_or_switched_before_running(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
) -> None:
    import uuid

    task, agent = await _claimed(
        db_engine, db_session, monkeypatch, payload={key: str(uuid.uuid4())}
    )
    await _run_claimed(db_engine, task)
    # 续跑属于已经开始的那次执行：不换席位、不放回队列（这里续跑本身因无登记而被拒）。
    assert agent.calls == [] and await _events(db_session) == []
    current = await db_session.get(Task, task.id, populate_existing=True)
    assert current is not None and current.status != "queued"
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None and run.status == "failed"


async def test_cron_run_goes_ahead_when_the_quota_wait_is_over_the_limit(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import auto_switch_act

    since = (datetime.now(UTC) - auto_switch_act.WAIT_MAX - timedelta(days=1)).isoformat()
    task, _ = await _claimed(
        db_engine, db_session, monkeypatch, payload={"quota_wait_since": since}, spare=False
    )
    fake = await _run_claimed(db_engine, task)
    assert len(fake.requests) == 1
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None and run.status == "success"


async def test_cron_run_goes_ahead_when_there_is_no_resume_time_to_wait_for(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import auto_switch_act

    async def no_time(*args: object, **kwargs: object) -> auto_switch_act.Act:
        return auto_switch_act.Act("wait", resume_at=None)

    monkeypatch.setattr(auto_switch_act, "ensure_within", no_time)
    task, _ = await _claimed(db_engine, db_session, monkeypatch, spare=False)
    fake = await _run_claimed(db_engine, task)
    assert len(fake.requests) == 1


async def test_cron_run_that_cannot_be_put_back_is_finished_as_cancelled_not_left_hanging(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, _ = await _claimed(db_engine, db_session, monkeypatch, spare=False)
    task.cancel_requested_at = datetime.now(UTC)
    await db_session.commit()
    await _run_claimed(db_engine, task)
    # 被请求取消的放不回队列：照常走执行的收尾（按取消结单），不能停在认领状态。
    current = await db_session.get(Task, task.id, populate_existing=True)
    assert current is not None and current.status not in ("queued", "claimed")
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None and run.status == "failed"
    assert (run.error_message or "") == "cancelled"


async def test_cron_run_goes_ahead_when_putting_it_back_in_the_queue_fails(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.runtime.worker import cron_handler

    async def boom(*args: object, **kwargs: object) -> bool:
        raise RuntimeError("boom")

    task, _ = await _claimed(db_engine, db_session, monkeypatch, spare=False)
    monkeypatch.setattr(cron_handler.tasks, "defer", boom)
    fake = await _run_claimed(db_engine, task)
    assert len(fake.requests) == 1
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None and run.status == "success"


async def test_cron_run_waits_a_few_seconds_while_a_switch_is_in_flight_without_counting_it(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    task, agent = await _claimed(db_engine, db_session, monkeypatch, spare=False)
    bot = await db_session.get(Bot, task.bot_id)
    assert bot is not None
    bot.workspace_state = "migrating"
    bot.workspace_deadline = datetime.now(UTC) + timedelta(hours=1)
    await db_session.commit()
    now = datetime.now(UTC)
    fake = await _run_claimed(db_engine, task)
    assert fake.requests == [] and agent.calls == []
    waiting = await db_session.get(Task, task.id, populate_existing=True)
    assert waiting is not None and waiting.status == "queued"
    assert timedelta(seconds=10) < waiting.run_after - now < timedelta(seconds=25)
    # 不是这次调用排的切换：不计入这条任务引发的切换次数；等待的起点记下来。
    assert int(waiting.payload.get("auto_switches") or 0) == 0
    assert waiting.payload["quota_wait_since"]


async def test_cron_run_counts_the_switch_it_started_itself(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import auto_switch_act

    async def started(*args: object, **kwargs: object) -> auto_switch_act.Act:
        return auto_switch_act.Act("relay", started=True)

    monkeypatch.setattr(auto_switch_act, "ensure_within", started)
    task, _ = await _claimed(db_engine, db_session, monkeypatch, spare=False)
    await _run_claimed(db_engine, task)
    waiting = await db_session.get(Task, task.id, populate_existing=True)
    assert waiting is not None and waiting.status == "queued"
    assert waiting.payload["auto_switches"] == 1


async def test_cron_run_goes_ahead_when_a_switch_stays_in_flight_over_the_limit(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import auto_switch_act

    since = (datetime.now(UTC) - auto_switch_act.WAIT_MAX - timedelta(days=1)).isoformat()
    task, _ = await _claimed(
        db_engine, db_session, monkeypatch, payload={"quota_wait_since": since}, spare=False
    )
    bot = await db_session.get(Bot, task.bot_id)
    assert bot is not None
    bot.workspace_state = "migrating"
    bot.workspace_deadline = datetime.now(UTC) + timedelta(hours=1)
    await db_session.commit()
    fake = await _run_claimed(db_engine, task)
    assert len(fake.requests) == 1
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None and run.status == "success"


async def test_disabled_cron_job_fails_as_before_without_switching_or_waiting(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid

    from coreman.core.db.models import CronJob

    task, agent = await _claimed(db_engine, db_session, monkeypatch)

    cron = await db_session.get(CronJob, uuid.UUID(task.payload["cron_job_id"]))
    assert cron is not None
    cron.enabled = False
    await db_session.commit()
    fake = await _run_claimed(db_engine, task)
    assert fake.requests == [] and agent.calls == [] and await _events(db_session) == []
    current = await db_session.get(Task, task.id, populate_existing=True)
    assert current is not None and current.status != "queued"
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None and run.status == "failed"


def _raise_on_limit_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    """撞限后的那一次自动切换在 `ensure_within` 之外就出错（执行前的那次照常）。"""
    from coreman.core.bots import auto_switch_act

    real = auto_switch_act.ensure_within

    async def picky(*args: object, **kwargs: object) -> auto_switch_act.Act:
        if kwargs.get("trigger") == "limit_hit":
            raise RuntimeError("boom")
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(auto_switch_act, "ensure_within", picky)


async def _assert_reported_as_before(db_session: AsyncSession, run: CronRun) -> None:
    assert run.status == "failed" and (run.error_message or "").startswith("rate_limited")
    item = await db_session.scalar(select(OutboxItem))
    assert item is not None and "运行时额度用完" in item.payload["markdown"]


async def test_cron_run_is_reported_as_before_when_the_switch_after_a_limit_hit_raises(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _raise_on_limit_hit(monkeypatch)
    _, _, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "on")
    await _assert_reported_as_before(db_session, run)


async def test_cron_run_is_reported_as_before_when_recording_the_limit_hit_raises(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import auto_switch

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch, "observe", boom)
    _, _, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "observe")
    await _assert_reported_as_before(db_session, run)


async def test_cron_run_is_reported_as_before_when_recording_the_limit_hit_is_too_slow(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from coreman.core.bots import auto_switch
    from coreman.runtime.worker import cron_handler

    async def slow(*args: object, **kwargs: object) -> None:
        await asyncio.sleep(3)

    monkeypatch.setattr(auto_switch, "observe", slow)
    monkeypatch.setattr(cron_handler, "OBSERVE_TIMEOUT_SECONDS", 0.05)
    started = time.monotonic()
    _, _, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "observe")
    assert time.monotonic() - started < 2.5
    await _assert_reported_as_before(db_session, run)


async def test_cron_run_cancelled_after_hitting_the_limit_triggers_no_switch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = make_session_factory(db_engine)
    original = CronRunHandler._consume

    async def cancel_then_consume(self, ctx, gen, bot):  # type: ignore[no-untyped-def]
        async with factory() as session:
            current = await session.get(Task, ctx.task.id)
            assert current is not None
            current.cancel_requested_at = datetime.now(UTC)
            await session.commit()
        return await original(self, ctx, gen, bot)

    monkeypatch.setattr(CronRunHandler, "_consume", cancel_then_consume)
    _, agent, run = await _limit_hit_run(db_engine, db_session, monkeypatch, "on")
    # 按取消结单，没有记成撞限失败：不换席位、不留记录。
    assert (run.error_message or "") == "cancelled"
    assert agent.calls == [] and await _events(db_session) == []


async def test_cron_run_goes_ahead_at_once_on_the_runtime_it_was_rebound_to(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """账号用完、另一台看得见同一份工作目录的实例有余量：只改绑定，这次执行不用放回队列。"""
    from coreman.core.db.models import RelayServer
    from tests.integration.auto_switch_helpers import mirror_ready, other_relay

    task, _ = await _claimed(db_engine, db_session, monkeypatch, spare=False)
    bot = await db_session.get(Bot, task.bot_id)
    assert bot is not None
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)

    fake = await _run_claimed(db_engine, task)

    assert len(fake.requests) == 1
    done = await db_session.get(Task, task.id, populate_existing=True)
    assert done is not None and done.status == "succeeded"
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    run = await db_session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run is not None and run.status == "success"
    # 这次执行落在新实例上。
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and log.relay_server_id == spare.id
    assert [e.outcome for e in await _events(db_session)] == ["switched"]
    assert await db_session.scalar(select(Task.id).where(Task.kind == "relay_switch")) is None


@pytest.mark.parametrize("owner_listed", [False, True])
async def test_run_reporting_incomplete_is_recorded_and_owner_told(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch, owner_listed: bool
) -> None:
    from coreman.core.i18n.messages import msg
    from tests.fakes import fake_relay as fr

    monkeypatch.setitem(
        fr.SCENARIOS,
        "incomplete",
        lambda: [
            fr._text("广告表已迁库，日报未生成。"),
            fr._text("\nCRON_INCOMPLETE: 数据表不存在"),
            fr.FINISH,
            fr._chunk(None, usage=fr.USAGE),
            fr.DONE,
        ],
    )
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    if owner_listed:
        row.target_users = [str(row.created_by)]
    db_session.add(
        UserReached(bot_id=row.bot_id, user_id=row.created_by, platform_chat_id="creator-dm")
    )
    await db_session.commit()
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("incomplete")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "incomplete"
    assert run.reply == "广告表已迁库，日报未生成。"
    assert run.error_message == "cron_incomplete: 数据表不存在"
    await db_session.refresh(row)
    assert row.last_status == "incomplete"
    items = (await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()
    group = [item for item in items if item.target.get("chat_id") == "test-group"]
    pushed = group[0].payload["markdown"]
    assert msg("cron_incomplete_notice", reason="数据表不存在") in pushed
    assert "CRON_INCOMPLETE" not in pushed
    told = [item for item in items if "定时任务本次未完成" in str(item.payload)]
    assert len(told) == (0 if owner_listed else 1)
    log = await db_session.scalar(select(ChatLog))
    assert log is not None and log.status == "error" and log.error_code == "cron_incomplete"
    assert (await tasks.get(db_session, task.id)).status == "succeeded"  # type: ignore[union-attr]


async def test_skipped_run_writes_no_chat_log(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    await job(
        db_session,
        now,
        precheck_script='def should_trigger(ctx):\n return {"trigger": False, "reason": "quiet"}',
    )
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: FakeRelay().client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "skipped"
    assert await db_session.scalar(select(ChatLog)) is None


@pytest.mark.parametrize(
    "failure, task_status, code, said",
    [
        (httpx.ReadTimeout("no bytes"), "timed_out", "timeout", "秒无字节"),
        (httpx.ConnectError("refused"), "failed", "RelayError", "连接失败"),
    ],
)
async def test_a_run_that_cannot_reach_the_runtime_says_why(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    failure: httpx.TransportError,
    task_status: str,
    code: str,
    said: str,
) -> None:
    """超时、连不上运行时：执行记录和推送里都说得清原因，不能只写 RelayError。"""

    class Broken(FakeRelay):
        async def _handle(self, request: httpx.Request) -> httpx.Response:
            raise failure

    now = datetime(2026, 1, 5, 12, tzinfo=UTC)
    await job(db_session, now, target_chats=["test-group"])
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = Broken()
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "failed" and run.error_message is not None
    assert run.error_message.startswith(f"{code}: ") and said in run.error_message
    row = await db_session.get(Task, task.id, populate_existing=True)
    assert row is not None and (row.status, row.error_code) == (task_status, code)
    item = await db_session.scalar(select(OutboxItem))
    assert item is not None and said in item.payload["markdown"]


async def test_text_before_a_question_is_filtered_like_any_other_reply(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    ask = SCENARIOS["ask_user"]()
    frames = [_text("密钥是 sk-demo-998877665544"), *ask[1:]]
    monkeypatch.setitem(SCENARIOS, "leaks_then_asks", lambda: frames)
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    bot = await db_session.get(Bot, row.bot_id)
    assert bot is not None
    bot.env_vars_enc = Cipher(MASTER).encrypt(
        json.dumps({"MY_API_KEY": "sk-demo-998877665544"}), ENV_AAD
    )
    await db_session.commit()
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    relay = FakeRelay("leaks_then_asks")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: relay.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun).execution_options(populate_existing=True))
    log = await db_session.scalar(select(ChatLog))
    assert run is not None and run.error_message == "interactive_answer_required"
    assert log is not None and log.response_content is not None
    for kept in (run.reply or "", log.response_content):
        assert kept.startswith("密钥是 ") and "sk-demo-998877665544" not in kept


async def _attach_external_model(
    session: AsyncSession, bot_id: uuid.UUID, *, slug: str = "gw"
) -> str:
    bot = await session.get(Bot, bot_id)
    assert bot is not None and bot.relay_server_id is not None
    relay = await session.get(RelayServer, bot.relay_server_id)
    assert relay is not None and relay.runtime_node_id is not None
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    # 当前仅 OpenCode 支持外部模型供应商。
    relay.model_provider = "opencode"
    caps = dict(node.capabilities or {})
    cap = dict(caps.get("opencode") or {})
    cap["installed"] = True
    cap["login"] = "ready"
    cap["custom_provider_v1"] = True
    caps["opencode"] = cap
    node.capabilities = caps
    ext_model = f"opencode/ext/{slug}/claude-sonnet-4-6"
    bot.model = ext_model
    provider = ModelProvider(
        slug=slug,
        display_name="测试网关",
        endpoints={"openai_chat": "https://gw.example.com/v1"},
        api_key_enc=encrypt_api_key(Cipher(MASTER), "sk-cron-secret"),
        models=[
            {
                "id": "claude-sonnet-4-6",
                "display_name": "Sonnet 4.6",
            }
        ],
        is_active=True,
    )
    session.add(provider)
    await session.flush()
    binding = RelayProviderBinding(
        relay_server_id=relay.id,
        provider_id=provider.id,
        protocol="openai_chat",
        allowed_models=["claude-sonnet-4-6"],
        is_active=True,
    )
    binding.provider = provider
    session.add(binding)
    await session.commit()
    return ext_model


async def test_cron_external_model_dispatches_provider_config(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    ext_model = await _attach_external_model(db_session, row.bot_id)
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "success"
    assert len(fake.requests) == 1
    assert fake.requests[0]["model"] == ext_model
    assert fake.requests[0]["provider_config"] == {
        "slug": "gw",
        "protocol": "openai_chat",
        "base_url": "https://gw.example.com/v1",
        "api_key": "sk-cron-secret",
        "model_id": "claude-sonnet-4-6",
        "allowed_models": ["claude-sonnet-4-6"],
        "extra_headers": {},
    }


async def test_cron_external_model_unavailable_fails_without_fallback(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    bot = await db_session.get(Bot, row.bot_id)
    assert bot is not None and bot.relay_server_id is not None
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    assert relay is not None and relay.runtime_node_id is not None
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    relay.model_provider = "opencode"
    caps = dict(node.capabilities or {})
    caps["opencode"] = {
        **(caps.get("opencode") or {}),
        "installed": True,
        "login": "ready",
        "custom_provider_v1": True,
    }
    node.capabilities = caps
    bot.model = "opencode/ext/gw/missing-model"
    await db_session.commit()

    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    assert fake.requests == []
    run = await db_session.scalar(
        select(CronRun).execution_options(populate_existing=True).order_by(CronRun.id.desc())
    )
    assert run is not None and run.status == "failed"
    assert run.error_message is not None
    assert run.error_message.startswith("external_provider_unavailable:")
    refreshed = await db_session.get(Task, task.id, populate_existing=True)
    assert refreshed is not None and refreshed.status == "failed"


@pytest.mark.parametrize("external", [True, False])
async def test_cron_gateway_limit_is_not_the_subscription_accounts(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    external: bool,
) -> None:
    """外部供应商的限流不把节点的订阅账号记成用完；订阅模型撞限照旧记。"""
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    await _attach_external_model(db_session, row.bot_id)
    if not external:
        bot = await db_session.get(Bot, row.bot_id)
        assert bot is not None
        bot.model = "opencode/opencode-go/kimi-k3"
        await db_session.commit()
    marked: list[object] = []

    async def note(_session: AsyncSession, relay_id: uuid.UUID, _seat: str | None) -> None:
        marked.append(relay_id)

    monkeypatch.setattr("coreman.runtime.worker.cron_handler.note_limit_hit", note)
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("opencode_usage_limit")
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "failed"
    assert bool(marked) is not external
