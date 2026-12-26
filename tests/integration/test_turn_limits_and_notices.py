"""群里那几类回合的时限与交代：调度回合到点就停、认领过的插话要有下文、没动静的提醒挂在提问下。"""

import asyncio
from collections.abc import Callable

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import dispatch, group_observe, liveness
from coreman.core.db.models import InboundEvent, OutboxItem, Task, WorkTask
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes import fake_relay
from tests.fakes.fake_relay import DONE, SCENARIOS, FakeRelay, _chunk, _text, _tool
from tests.integration.test_background_runs import feishu_bot, feishu_task
from tests.integration.test_group_dispatch import _dispatch_turn, plan
from tests.integration.test_group_observe import _interjection_turn
from tests.integration.worker_helpers import build_ctx

HAND_OVER = plan(
    action="create",
    reason="数据问题",
    tasks=[{"title": "查上周退货率", "assignee": "data_bot", "summary": "算出上周退货率"}],
)


def _node(monkeypatch: pytest.MonkeyPatch, make: Callable[[], FakeRelay]) -> list[FakeRelay]:
    """`_dispatch_turn` 自己建假节点：换成这里造的，并把它交出来。"""
    made: list[FakeRelay] = []

    def build(_scenario: str) -> FakeRelay:
        made.append(make())
        return made[-1]

    monkeypatch.setattr(fake_relay, "FakeRelay", build)
    return made


async def test_a_dispatch_turn_that_takes_too_long_is_cut_off(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dispatch, "LIMIT_SECONDS", 0.1)
    monkeypatch.setattr(ChatTaskHandler, "TICK_SECONDS", 0.05)
    # 决定要过几秒才出得来，早就过了调度时限。
    nodes = _node(monkeypatch, lambda: FakeRelay("dispatch_plan", first_byte_delay=3))
    _, _, stream, decision, _, _ = await _dispatch_turn(
        db_engine, db_session, monkeypatch, HAND_OVER, mode="on"
    )
    assert decision.outcome == "dispatch_failed"
    assert decision.dispatch["error"] == "dispatch_timeout"
    # 断开节点就是让那边的命令行停下。
    assert [node.aborted for node in nodes] == [1]
    turn = await db_session.get(Task, stream.task_id, populate_existing=True)
    assert turn is not None and turn.status == "cancelled"
    assert list(await db_session.scalars(select(WorkTask))) == []
    assert stream.final_text == group_observe.NO_REPLY


async def test_a_dispatch_turn_that_breaks_off_is_not_taken_as_a_decision(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """节点写完决定才报错：这一轮没有正常结束，写出来的不能当决定执行。"""
    script = [_text(HAND_OVER), _chunk(None, finish="error"), DONE]
    monkeypatch.setitem(SCENARIOS, "plan_cut_off", lambda: script)
    _node(monkeypatch, lambda: FakeRelay("plan_cut_off"))
    _, _, stream, decision, _, _ = await _dispatch_turn(
        db_engine, db_session, monkeypatch, HAND_OVER, mode="on"
    )
    assert list(await db_session.scalars(select(WorkTask))) == []
    turn = await db_session.get(Task, stream.task_id, populate_existing=True)
    assert turn is not None and turn.status == "failed" and turn.error_code
    # 记录里留着原因和它写到哪了，群里不出声。
    assert decision.outcome == "dispatch_failed"
    assert decision.dispatch["error"] == turn.error_code
    assert "查上周退货率" in decision.dispatch["raw"]
    assert stream.final_text == group_observe.NO_REPLY


@pytest.mark.parametrize(
    ("scenario", "said", "outcome"),
    [
        ("observe_silent", "observe_ack_vetoed", "vetoed"),
        ("error_finish", "observe_ack_failed", "failed"),
    ],
)
async def test_an_interjection_that_said_it_was_looking_always_follows_up(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    said: str,
    outcome: str,
) -> None:
    """回过「我看一下」之后，判断不用说、或者没做成，都要补一句，不能没有下文。"""
    monkeypatch.setattr(group_observe, "INTERJECT_ACK_SECONDS", 0)
    _, stream, decision, state = await _interjection_turn(
        db_engine, db_session, scenario, monkeypatch, interjected_before=True
    )
    [ack] = await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert ack.payload["text"] == msg("observe_ack")
    assert stream.final_text == msg(said)
    assert decision.outcome == outcome
    # 群里确实多了一句它说的话。
    assert state.bot_streak == 1


class Impatient(ChatTaskHandler):
    TICK_SECONDS = 0.05
    SILENT_WARN_SECONDS = 0.05


async def test_the_quiet_notice_in_a_feishu_group_hangs_under_the_question(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """群里同时有几件事：提醒卡回复提问的那条消息，才看得出问的是哪一件。"""
    monkeypatch.setattr(liveness, "QUIET_NOTIFY_SECONDS", 0)
    bot, _ = await feishu_bot(db_session)
    task = await feishu_task(db_session, bot, "找一下脚本", chat_type="group", chat_id="oc_group")
    question = await db_session.get(InboundEvent, task.inbound_event_id)
    assert question is not None
    script = [_tool("Bash", "t1", '{"command": "find . -name a"}'), _text("不会到这里"), DONE]
    monkeypatch.setitem(SCENARIOS, "goes_quiet", lambda: script)
    relay = FakeRelay("goes_quiet", chunk_delay=60)
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _r: relay.client())
    running = asyncio.create_task(Impatient().run(ctx))
    wanted = select(OutboxItem).where(OutboxItem.dedupe_key == f"{task.id}:quiet_notice")
    try:
        async with asyncio.timeout(15):
            while (notice := await db_session.scalar(wanted)) is None:
                await db_session.commit()
                await asyncio.sleep(0.02)
    finally:
        ctx.cancel_reason = "user_stop"
        ctx.cancel_event.set()
        await asyncio.wait_for(running, 15)
    await ctx.chat_logs.drain(5)
    assert notice.target == {"chat_id": "oc_group", "message_id": question.platform_msg_id}
    assert notice.payload["_reply"] is True and "card" in notice.payload
