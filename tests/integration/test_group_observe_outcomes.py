"""群聊旁听判断的收尾：判断期间又忙起来、判断服务不可用、旁听已关、忙得太久，都不多说一句。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import dispatch
from coreman.core.chat.decider import Decision, OpenAIDecider
from coreman.core.db.models import Bot, GroupObserveDecision, GroupObserveState, Task
from tests.integration.test_group_dispatch import dispatcher_bot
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

QUESTION = "上周退货率多少？有人知道吗"


@pytest.fixture(autouse=True)
def several_people(monkeypatch: pytest.MonkeyPatch) -> None:
    """群里不止一位真人（调度员会去飞书查人数）。"""

    async def human_count(*_args: Any) -> int:
        return 3

    monkeypatch.setattr(dispatch, "human_count", human_count)


class SlowDecider(FakeDecider):
    """判断模型还没答完，群里又发生了一件事。"""

    def __init__(self, meanwhile: Any) -> None:
        super().__init__(0.9)
        self.meanwhile = meanwhile

    async def should_interject(self, state: Any, *, instruction: str | None = None) -> Decision:
        await self.meanwhile()
        return await super().should_interject(state, instruction=instruction)


async def asked(session: AsyncSession, bot: Bot, *, quiet: float = 30) -> Task:
    """群里有人问了一句、已经安静了一会儿；返回排好的判断任务。"""
    await say(session, bot, "om1", QUESTION)
    await quiet_down(session, bot, quiet)
    (observe,) = await tasks_of(session, bot, "group_observe")
    return observe


async def decision_of(session: AsyncSession, bot: Bot) -> GroupObserveDecision | None:
    return await session.scalar(
        select(GroupObserveDecision)
        .where(GroupObserveDecision.bot_id == bot.id)
        .execution_options(populate_existing=True)
    )


# ---- 判断期间又开始回复 -----------------------------------------------------


async def test_a_mention_during_the_judgement_takes_the_batch(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await observing_bot(db_session)
    observe = await asked(db_session, bot)

    async def mentioned() -> None:
        await say(db_session, bot, "om2", "@销售 帮忙看下退货率", mentions_bot=True)

    decider = SlowDecider(mentioned)
    done = await run_observe(db_engine, db_session, observe, decider)
    assert done.status == "succeeded" and len(decider.calls) == 1
    # 只有被 @ 的那一轮，没有再排一个插话回合。
    (turn,) = await tasks_of(db_session, bot, "chat")
    assert "origin" not in turn.payload
    row = await decision_of(db_session, bot)
    assert row is not None and row.outcome == "busy" and row.task_id is None


async def test_a_dispatcher_already_at_work_is_not_given_the_batch_twice(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await dispatcher_bot(db_session, "on")
    observe = await asked(db_session, bot)

    async def another_round() -> None:
        db_session.add(
            Task(
                bot_id=bot.id,
                kind="chat",
                payload={},
                session_key=dispatch.session_key(CHAT),
                status="running",
            )
        )
        await db_session.commit()

    decider = SlowDecider(another_round)
    done = await run_observe(db_engine, db_session, observe, decider)
    assert done.status == "succeeded" and len(decider.calls) == 1
    (running,) = await tasks_of(db_session, bot, "chat")
    assert running.payload == {}
    row = await decision_of(db_session, bot)
    assert row is not None and row.outcome == "busy" and row.task_id is None


async def two_bots_want_to_speak(
    engine: AsyncEngine, session: AsyncSession
) -> tuple[Bot, Task, Bot, Task]:
    """同一条消息两个机器人都判断该说话，在等着选谁接；返回更合适的那个在前。"""
    sales = await observing_bot(session)
    ops = await another_observing_bot(session, sales, "ops_bot", "运维")
    for bot in (sales, ops):
        await say(session, bot, "om1", QUESTION)
        await quiet_down(session, bot)
    (sales_pick,) = await judge(engine, session, sales, 0.9)
    (ops_pick,) = await judge(engine, session, ops, 0.6)
    return sales, sales_pick, ops, ops_pick


async def test_a_mention_while_waiting_to_be_picked_takes_the_batch(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    sales, pick, _, _ = await two_bots_want_to_speak(db_engine, db_session)
    await say(db_session, sales, "om2", "@销售 帮忙看下退货率", mentions_bot=True)
    done = await run_observe(db_engine, db_session, pick, None)
    assert done.status == "succeeded"
    (turn,) = await tasks_of(db_session, sales, "chat")
    assert "origin" not in turn.payload
    row = await decision_of(db_session, sales)
    assert row is not None and row.outcome == "busy" and row.task_id is None


# ---- 判断服务不可用 ---------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        (httpx.Response(500, json={"error": "overloaded"}), "error"),
        (
            httpx.Response(200, json={"answers": [{"name": "interject", "type": "refusal"}]}),
            "refused",
        ),
    ],
    ids=["error", "refused"],
)
async def test_a_judgement_without_an_answer_is_recorded_and_stays_quiet(
    db_engine: AsyncEngine, db_session: AsyncSession, reply: httpx.Response, outcome: str
) -> None:
    """判断服务出错、模型拒答：都不说话，判断记录里各写各的原因，管理员看得出是哪一种。"""
    bot = await observing_bot(db_session)
    observe = await asked(db_session, bot)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: reply)) as http:
        done = await run_observe(
            db_engine, db_session, observe, OpenAIDecider("test-key", "demo-model", http=http)
        )
    assert done.status == "succeeded" and done.result["outcome"] == outcome
    assert await tasks_of(db_session, bot, "chat") == []
    row = await decision_of(db_session, bot)
    assert row is not None and row.outcome == outcome and row.probability is None


@pytest.mark.usefixtures("runtime_settings")
async def test_no_judgement_service_means_quiet_not_failed_tasks(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已开旁听的部署去掉了判断服务的密钥：记一条「没配」，任务照常结束。"""
    from coreman.core.config import get_settings, reset_settings_cache

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    reset_settings_cache()
    assert not get_settings().decision_ready
    bot = await observing_bot(db_session)
    done = await run_observe(db_engine, db_session, await asked(db_session, bot), None)
    assert done.status == "succeeded" and done.result == {"skipped": "unconfigured"}
    assert await tasks_of(db_session, bot, "chat") == []
    row = await decision_of(db_session, bot)
    assert row is not None and row.outcome == "unconfigured"


# ---- 旁听已关、忙得太久 -----------------------------------------------------


@pytest.mark.parametrize("change", ["observe_off", "bot_disabled"])
async def test_a_queued_judgement_is_dropped_once_observing_is_off(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str
) -> None:
    bot = await dispatcher_bot(db_session, "on")
    observe = await asked(db_session, bot)
    if change == "observe_off":
        bot.group_observe = "off"
    else:
        bot.enabled = False
    await db_session.commit()
    decider = FakeDecider(0.9)
    done = await run_observe(db_engine, db_session, observe, decider)
    assert (done.status, done.error_code) == ("cancelled", "observe_off")
    assert decider.calls == [] and await tasks_of(db_session, bot, "chat") == []
    assert await decision_of(db_session, bot) is None


@pytest.mark.parametrize("change", ["off", "shadow", "bot_disabled"])
async def test_nobody_is_picked_to_speak_after_observing_is_off(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str
) -> None:
    """判断完在等着选谁接话时，管理员关掉旁听、改成只记录，或停用了它：不再插话。"""
    sales, pick, _, _ = await two_bots_want_to_speak(db_engine, db_session)
    if change == "bot_disabled":
        sales.enabled = False
    else:
        sales.group_observe = change
    await db_session.commit()
    done = await run_observe(db_engine, db_session, pick, None)
    assert (done.status, done.error_code) == ("cancelled", "observe_off")
    assert await tasks_of(db_session, sales, "chat") == []


async def test_a_batch_is_given_up_after_half_an_hour_of_being_busy(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await observing_bot(db_session)
    await say(db_session, bot, "om0", "@销售 昨天订单多少", mentions_bot=True)
    observe = await asked(db_session, bot, quiet=timedelta(minutes=29).total_seconds())
    decider = FakeDecider(0.9)
    # 没到半小时：照旧等那一轮做完。
    waiting = await run_observe(db_engine, db_session, observe, decider)
    assert waiting.status == "queued" and await decision_of(db_session, bot) is None
    await quiet_down(db_session, bot, timedelta(minutes=31).total_seconds())
    done = await run_observe(db_engine, db_session, observe, decider)
    assert done.status == "succeeded" and done.result == {"skipped": "busy"}
    assert decider.calls == [] and len(await tasks_of(db_session, bot, "chat")) == 1
    row = await decision_of(db_session, bot)
    assert row is not None and row.outcome == "busy"
    # 这一批不再惦记：之后来的消息重新开始攒。
    state = await db_session.get(GroupObserveState, (bot.id, CHAT), populate_existing=True)
    assert state is not None and state.pending_since is None
