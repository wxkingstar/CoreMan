"""工作进程处理到一半，别处正好改了同一件事：以先提交的为准，不按旧状态多做一步。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import group_observe
from coreman.core.chat import human_collaboration as human
from coreman.core.db.models import (
    AssistantGap,
    Bot,
    BotAllowedUser,
    BotCollaboration,
    BotHumanPartner,
    CronJob,
    CronRun,
    GroupObserveDecision,
    HumanCollaboration,
    OutboxItem,
    Task,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.commands import CommandHandler
from coreman.runtime.worker.cron_handler import CronRunHandler
from coreman.runtime.worker.group_observe import GroupObserveHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_assistant_gap_tools as gap_cards
from tests.integration import test_bot_collaboration as peers
from tests.integration.held_back import Pause, hold_heartbeat, release, settle, uncommitted
from tests.integration.lockstep import at_once
from tests.integration.test_command_handler import _command_task, _receipt
from tests.integration.test_cron_handler import claim
from tests.integration.test_cron_scheduler import job
from tests.integration.test_group_observe import (
    CHAT,
    FakeDecider,
    another_observing_bot,
    judge,
    observing_bot,
    quiet_down,
    run_observe,
    say,
    tasks_of,
)
from tests.integration.worker_helpers import build_ctx

# ---- 文字命令 ---------------------------------------------------------------


async def test_a_stop_typed_while_access_is_being_narrowed_follows_the_new_list(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, actor, _, _, _ = await peers.setup(db_session)
    other = User(login_name="insider", display_name="名单里的人")
    db_session.add(other)
    await db_session.commit()
    stop = await _command_task(db_session, bot, "stop", "group", sender="human-id")

    async with uncommitted(db_engine) as gate:
        # 与管理页保存可用名单一样：先占住员工那一行，再改名单。
        await gate.execute(select(Bot.id).where(Bot.id == bot.id).with_for_update())
        gate.add(BotAllowedUser(bot_id=bot.id, user_id=other.id))
        await gate.flush()
        running = asyncio.create_task(CommandHandler().run(build_ctx(db_engine, stop)))
        assert await release(db_engine, gate, running) == [None]

    assert await _receipt(db_session, stop.id) == msg("no_permission")
    row = await db_session.scalar(
        select(BotCollaboration).execution_options(populate_existing=True)
    )
    assert row is not None and row.status == "requested"


async def test_a_stop_does_not_undo_a_collaboration_that_just_finished(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _, _, source, row = await peers.setup(db_session)
    stop = await _command_task(db_session, bot, "stop", "group", sender="human-id")

    async with uncommitted(db_engine) as gate:
        await gate.execute(
            update(BotCollaboration)
            .where(BotCollaboration.id == row.id)
            .values(status="completed", response="还有 3 件")
        )
        running = asyncio.create_task(CommandHandler().run(build_ctx(db_engine, stop)))
        assert await release(db_engine, gate, running) == [None]

    await db_session.refresh(row)
    assert (row.status, row.error) == ("completed", None)
    # 已经做完的协作不再对群里说「已停止，未获得完整反馈」。
    said = await db_session.scalars(
        select(OutboxItem.id).where(OutboxItem.dedupe_key == f"collaboration:{row.id}:closed")
    )
    assert list(said) == []


async def test_a_stop_also_ends_a_collaboration_that_is_just_moving_on(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _, _, _, row = await peers.setup(db_session)
    stop = await _command_task(db_session, bot, "stop", "group", sender="human-id")

    async with uncommitted(db_engine) as gate:
        # 求助正好发出去、状态往前走了一步：仍在进行中，不能因为它此刻被占着就漏掉。
        await gate.execute(
            update(BotCollaboration)
            .where(BotCollaboration.id == row.id)
            .values(status="waiting_helper")
        )
        running = asyncio.create_task(CommandHandler().run(build_ctx(db_engine, stop)))
        assert await release(db_engine, gate, running) == [None]

    await db_session.refresh(row)
    assert row.status == "cancelled"
    assert await _receipt(db_session, stop.id) == msg("stopped")


# ---- 定时任务 ---------------------------------------------------------------


async def due(engine: AsyncEngine, session: AsyncSession, **kw: Any) -> tuple[CronJob, Task]:
    """到点、已被领走、还没开始跑的一次执行。"""
    now = datetime.now(UTC)
    row = await job(session, now, target_chats=["test-group"], **kw)
    await run_tick(make_session_factory(engine), now)
    return row, await claim(session)


async def the_run(session: AsyncSession) -> CronRun:
    run = await session.scalar(select(CronRun).execution_options(populate_existing=True))
    assert run is not None
    return run


async def pushed(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(OutboxItem)) or 0)


def start_run(engine: AsyncEngine, task: Task, relay: FakeRelay) -> asyncio.Task[None]:
    ctx = build_ctx(engine, task, relay_client_factory=lambda _: relay.client())
    return asyncio.create_task(CronRunHandler().run(ctx))


async def test_a_schedule_does_not_start_for_an_employee_being_disabled(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold_heartbeat(monkeypatch)
    row, task = await due(db_engine, db_session)
    relay = FakeRelay("normal")

    async with uncommitted(db_engine) as gate:
        await gate.execute(update(Bot).where(Bot.id == row.bot_id).values(enabled=False))
        assert await release(db_engine, gate, start_run(db_engine, task, relay)) == [None]

    assert relay.requests == []
    assert (await the_run(db_session)).status == "failed"


async def test_a_schedule_still_runs_while_the_employee_is_being_edited(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold_heartbeat(monkeypatch)
    row, task = await due(db_engine, db_session)
    relay = FakeRelay("normal")

    async with uncommitted(db_engine) as gate:
        # 只是改个简介：等保存完照常执行，不能当成员工不在了。
        await gate.execute(update(Bot).where(Bot.id == row.bot_id).values(description="日报员工"))
        assert await release(db_engine, gate, start_run(db_engine, task, relay)) == [None]

    assert len(relay.requests) == 1
    assert (await the_run(db_session)).status == "success"


async def test_a_run_cancelled_as_it_finishes_does_not_push_its_result(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold_heartbeat(monkeypatch)
    _, task = await due(db_engine, db_session)
    relay = FakeRelay("normal")

    async with uncommitted(db_engine) as gate:
        await tasks.request_cancel(gate, task.id, "cron_cancelled")
        assert await release(db_engine, gate, start_run(db_engine, task, relay)) == [None]

    assert len(relay.requests) == 1
    run = await the_run(db_session)
    assert (run.status, run.error_message, run.reply) == ("failed", "cancelled", None)
    await db_session.refresh(task)
    assert task.status == "cancelled" and await pushed(db_session) == 0


async def test_a_run_whose_schedule_is_deleted_midway_still_closes(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold_heartbeat(monkeypatch)
    row, task = await due(db_engine, db_session)
    # 模型刚答完、还没收尾。
    pause = Pause()
    monkeypatch.setattr(CronRunHandler, "_consume", pause.after(CronRunHandler._consume))

    async with uncommitted(db_engine) as gate:
        closing = start_run(db_engine, task, FakeRelay("normal"))
        await pause.reached.wait()
        # 本人删掉正在跑的定时任务：先占住定时任务，再请求取消这一轮，一起提交。
        doomed = await gate.get(CronJob, row.id, with_for_update=True)
        pause.go.set()
        await settle(db_engine, closing)
        # 收尾要排在定时任务后面等，不能先攥着任务行：那样删除和收尾会互相等死。
        await gate.get(Task, task.id, with_for_update={"nowait": True})
        await tasks.request_cancel(gate, task.id, "deleted")
        await gate.delete(doomed)
        assert await release(db_engine, gate, closing) == [None]

    run = await the_run(db_session)
    assert (run.status, run.error_message, run.cron_job_id) == ("failed", "cancelled", None)
    assert run.finished_at is not None and await pushed(db_session) == 0
    await db_session.refresh(task)
    assert task.status == "cancelled"


async def test_a_question_withdrawn_as_the_run_ends_is_not_sent_to_the_colleague(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold_heartbeat(monkeypatch)
    row, task = await due(db_engine, db_session)
    bot = await db_session.get(Bot, row.bot_id)
    helper = User(login_name="expert", display_name="库存专家")
    db_session.add(helper)
    await db_session.flush()
    assert bot is not None
    bot.platform = "feishu"
    db_session.add_all(
        [
            UserIdentity(user_id=row.created_by, platform="feishu", platform_user_id="creator-id"),
            UserIdentity(user_id=helper.id, platform="feishu", platform_user_id="expert-id"),
            BotHumanPartner(source_bot_id=bot.id, user_id=helper.id, responsibility="库存"),
        ]
    )
    await db_session.commit()
    ask = await human.request_help(
        db_session,
        task=task,
        source=None,
        actor=row.created_by,
        target_key=f"human:{helper.id}",
        question="差异原因？",
        cipher=None,
    )
    await db_session.commit()
    assert ask.status == "pending"

    async with uncommitted(db_engine) as gate:
        held = await gate.get(HumanCollaboration, ask.id, with_for_update=True)
        assert held is not None
        await human.close(gate, held, "cancelled", "协作伙伴已移除", notify=False)
        await gate.flush()
        assert await release(db_engine, gate, start_run(db_engine, task, FakeRelay("normal"))) == [
            None
        ]

    await db_session.refresh(ask)
    assert (ask.status, ask.error) == ("cancelled", "协作伙伴已移除")
    asked = await db_session.scalars(
        select(OutboxItem.id).where(OutboxItem.dedupe_key == f"human-collaboration:{ask.id}:ask")
    )
    assert list(asked) == []
    # 没人在等答复了：推送的是这次执行自己的结果，不是「已向同事求助」。
    assert (await the_run(db_session)).reply == "你好，世界\n\n。"


# ---- 群聊旁听 ---------------------------------------------------------------

QUESTION = "上周退货率多少？有人知道吗"


async def running(session: AsyncSession, task: Task) -> Task:
    task.status = "running"
    await session.commit()
    return task


async def test_muting_the_group_stops_a_judgement_that_is_about_to_start(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await observing_bot(db_session)
    await say(db_session, bot, "om1", QUESTION)
    await quiet_down(db_session, bot)
    (observe,) = await tasks_of(db_session, bot, "group_observe")
    await running(db_session, observe)
    decider = FakeDecider(0.9)

    async with uncommitted(db_engine) as gate:
        await group_observe.set_muted(gate, bot.id, CHAT, True)
        judging = asyncio.create_task(
            GroupObserveHandler(decider).run(build_ctx(db_engine, observe))
        )
        assert await release(db_engine, gate, judging) == [None]

    assert decider.calls == [] and await tasks_of(db_session, bot, "chat") == []
    assert await db_session.scalar(select(GroupObserveDecision.id)) is None


async def test_a_message_landing_as_the_judgement_starts_is_judged_with_the_batch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = await observing_bot(db_session)
    await say(db_session, bot, "om1", QUESTION)
    await quiet_down(db_session, bot)
    (first,) = await tasks_of(db_session, bot, "group_observe")
    await running(db_session, first)
    # 判断结果是不插话：重跑时没有正在回复的回合替它挡着。
    decider = FakeDecider(0.05)

    async with uncommitted(db_engine) as gate:
        # 新消息已记账、还没提交。
        with monkeypatch.context() as held:
            held.setattr(gate, "commit", gate.flush)
            await say(gate, bot, "om2", "那上个月的呢？")
        judging = asyncio.create_task(GroupObserveHandler(decider).run(build_ctx(db_engine, first)))
        assert await release(db_engine, gate, judging) == [None]

    # 有更新的消息：这一批留给它一起判断，不能先判断掉、再把它的待判断一并清了。
    assert decider.calls == []
    await quiet_down(db_session, bot)
    latest = (await tasks_of(db_session, bot, "group_observe"))[-1]
    # 同一个判断任务被放回队列又跑一遍，也只判断一次。
    for _ in range(2):
        await run_observe(db_engine, db_session, latest, decider)
    (judged,) = decider.calls
    assert [line["text"] for line in judged["recent_messages"]] == [QUESTION, "那上个月的呢？"]


async def test_only_one_bot_speaks_when_the_better_one_decides_a_moment_later(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    sales = await observing_bot(db_session)
    ops = await another_observing_bot(db_session, sales, "ops_bot", "运维")
    for bot in (sales, ops):
        await say(db_session, bot, "om1", QUESTION)
        await quiet_down(db_session, bot)
    (first,) = await judge(db_engine, db_session, sales, 0.6)
    await running(db_session, first)

    async with uncommitted(db_engine) as gate:
        # 销售选中了自己、插话回合还没提交时，更合适的运维才判断完，也来选。
        await gate.execute(select(Bot.id).where(Bot.id == sales.id).with_for_update())
        ours = asyncio.create_task(GroupObserveHandler(None).run(build_ctx(db_engine, first)))
        await settle(db_engine, ours)
        (second,) = await judge(db_engine, db_session, ops, 0.9)
        await running(db_session, second)
        theirs = asyncio.create_task(GroupObserveHandler(None).run(build_ctx(db_engine, second)))
        assert await release(db_engine, gate, ours, theirs) == [None, None]

    assert len(await tasks_of(db_session, sales, "chat")) == 1
    assert await tasks_of(db_session, ops, "chat") == []
    outcomes = await db_session.execute(
        select(GroupObserveDecision.bot_id, GroupObserveDecision.outcome)
    )
    assert dict(outcomes.tuples().all()) == {sales.id: "interject", ops.id: "yielded"}


async def test_each_batch_of_group_messages_gets_its_own_reply(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    sales = await observing_bot(db_session)
    ops = await another_observing_bot(db_session, sales, "ops_bot", "运维")
    # 有另一个旁听的机器人在群里，每一批都要先选谁接话再排插话回合。
    await say(db_session, ops, "om0", "大家好")
    for index, words in enumerate((QUESTION, "那上个月的呢？")):
        await say(db_session, sales, f"om{index + 1}", words)
        await quiet_down(db_session, sales)
        observe = (await tasks_of(db_session, sales, "group_observe"))[-1]
        await run_observe(db_engine, db_session, observe, FakeDecider(0.9))
        pick = (await tasks_of(db_session, sales, "group_observe"))[-1]
        assert pick.payload.get("decision_id"), "这一批没有进入选人"
        # 同一次选人被再跑一遍也只排一个回合。
        for _ in range(2):
            await run_observe(db_engine, db_session, pick, None)
        turns = await tasks_of(db_session, sales, "chat")
        assert len(turns) == index + 1
        await tasks.finish(db_session, turns[-1].id, status="succeeded")
        await db_session.commit()
    assert len({turn.inbound_event_id for turn in turns}) == 2


# ---- 个人助理的能力缺口申请卡 -----------------------------------------------


@pytest.mark.usefixtures("assistant_master")
async def test_a_double_clicked_gap_request_card_opens_one_request(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, scope = await gap_cards._requestable(db_session)
    submit = gap_cards._value(await gap_cards._stage(db_session, scope), "提交申请")
    factory = make_session_factory(db_engine)

    async def click() -> str:
        async with factory() as session:
            found = await session.get(Bot, bot.id)
            assert found is not None
            return await gap_cards._click(session, found, submit)

    results = await at_once(
        db_engine, select(AssistantGap.id).where(AssistantGap.bot_id == bot.id), click(), click()
    )

    assert sorted(results) == ["gap_request_stale", "gap_request_submitted"]
    [request] = await gap_cards._requests(db_session)
    assert request.status == "pending"
