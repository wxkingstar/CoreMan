"""审批单的执行、放弃与巡检撞在一起只有一个结局；一轮里同时暂存的写都在同一批；

「处理中」表情同时被两处撤时只撤一次；作废的批次只说明一次。
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import batch, dispatching, execute, marks, tower
from coreman.core.assistants.kinds import (
    APPROVAL_EXECUTE_KIND,
    APPROVAL_RESULT_KIND,
    BOT_HELP_KIND,
)
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AssistantApproval,
    AssistantMark,
    AssistantReport,
    InboundEvent,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal.policy import Scope
from coreman.core.systems_catalog import confirm as systems_confirm
from coreman.core.timeutils import utcnow
from tests.integration.approval_helpers import (
    CFG,
    FakeTower,
    assistant_turn,
    decided,
    install,
    install_tower,
    pending,
    queued,
    reply,
)
from tests.integration.dispatch_helpers import target_bot
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.given_up_meanwhile import given_up_meanwhile
from tests.integration.job_helpers import tasks_of
from tests.integration.test_assistant_approval_execute import approved, reload
from tests.integration.test_assistant_dispatch_approval import DISPATCH_CFG, owner_scope, submitted
from tests.integration.test_assistant_marks import Reactions
from tests.integration.test_assistant_write_batches import (
    away,
    cards,
    present,
    release,
    second_reply,
    stage,
    state_of,
)
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")

NOT_STARTED = "execution_not_started"
INTERRUPTED = "execution_interrupted"


@pytest.fixture(autouse=True)
def tower_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """部署配好了审批系统：本轮结束时合并提交读的是部署配置。"""
    monkeypatch.setattr(tower, "config", lambda settings, target=tower.TARGET: CFG)


async def told(session: AsyncSession) -> list[str]:
    """助理听到的结局，一次一个。"""
    return [task.payload["status"] for task in await queued(session, APPROVAL_RESULT_KIND)]


# 执行与巡检 --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("session_no", "code", "sent"),
    [(1, NOT_STARTED, 0), (3, INTERRUPTED, 1)],
    ids=["before_it_starts", "while_feishu_answers"],
)
async def test_a_write_the_sweep_already_closed_keeps_that_one_ending(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    session_no: int,
    code: str,
    sent: int,
) -> None:
    """还没开始的不再发出；已经发出的，迟到的结果不改结论，也不再报一次。"""
    row, job, feishu, fake = await approved(db_session, monkeypatch)
    cipher = Cipher(MASTER)
    status = await given_up_meanwhile(
        db_engine,
        lambda factory: execute.run(factory, cipher, row.id, job, CFG),
        CFG,
        session_no=session_no,
    )
    assert status == "failed"
    assert len(feishu.writes) == len(fake.redeemed) == sent
    row = await reload(db_session, row)
    assert (row.status, row.error_code, row.executed_at) == ("failed", code, None)
    assert fake.reported == [(row.approval_id, "failed", code)]
    assert await told(db_session) == ["failed"]


async def test_giving_up_after_the_sweep_does_not_change_the_reason(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    row, _, _, fake = await approved(db_session, monkeypatch)
    status = await given_up_meanwhile(
        db_engine, lambda factory: execute.give_up(factory, row.id, CFG), CFG, session_no=1
    )
    row = await reload(db_session, row)
    assert status == "failed" and (row.status, row.error_code) == ("failed", NOT_STARTED)
    assert fake.reported == [(row.approval_id, "failed", NOT_STARTED)]
    assert await told(db_session) == ["failed"]


@pytest.mark.parametrize(
    ("session_no", "code"),
    [(1, NOT_STARTED), (2, INTERRUPTED)],
    ids=["before_it_starts", "before_it_is_sent"],
)
async def test_a_request_to_a_colleague_the_sweep_closed_is_not_sent(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    session_no: int,
    code: str,
) -> None:
    """已经告诉助理没办成的调度，不能随后又派了出去。"""
    fake = install_tower(monkeypatch)
    _, _, scope = await owner_scope(db_session)
    target = await target_bot(db_session)
    row = await submitted(db_session, scope, target)
    await decided(db_session, row)
    status = await given_up_meanwhile(
        db_engine,
        lambda factory: dispatching.run(factory, row.id, DISPATCH_CFG),
        DISPATCH_CFG,
        session_no=session_no,
    )
    assert status == "failed" and await tasks_of(db_session, target, BOT_HELP_KIND) == []
    assert len(fake.redeemed) == session_no - 1
    row = await reload(db_session, row)
    assert (row.status, row.error_code) == ("failed", code)
    assert fake.reported == [(row.approval_id, "failed", code)]
    assert await told(db_session) == ["failed"]


async def two_stuck(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[AssistantApproval, AssistantApproval, FakeTower]:
    """两张批准了、执行任务却都已失败的单。"""
    _, fake = install(monkeypatch)
    _, _, scope = await assistant_turn(session)
    rows = [await pending(session, scope, call) for call in (reply(), second_reply())]
    for row in rows:
        await decided(session, row)
    for job in await queued(session, APPROVAL_EXECUTE_KIND):
        job.status = "failed"
    await session.commit()
    return rows[0], rows[1], fake


async def test_the_sweep_leaves_alone_a_write_finished_after_it_was_listed(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """列出两张之后，收第一张的工夫另一张记成了已执行：不再收它，也不再上报。"""
    first, second, fake = await two_stuck(db_session, monkeypatch)
    keys = {first.approval_id: first.id, second.approval_id: second.id}
    report = fake.report

    async def finish_the_other(
        cfg: tower.Config, approval_id: str, status: str, error: str | None = None
    ) -> None:
        await report(cfg, approval_id, status, error)
        [other] = [key for name, key in keys.items() if name != approval_id]
        async with make_session_factory(db_engine)() as session:
            await session.execute(text("SET LOCAL lock_timeout = '5s'"))
            await session.execute(
                text("UPDATE assistant_approvals SET status = 'executed' WHERE id = :id"),
                {"id": other},
            )
            await session.commit()

    monkeypatch.setattr(tower, "report", finish_the_other)
    later = utcnow() + execute.STUCK_AFTER + timedelta(minutes=1)
    async with uncommitted(db_engine) as session:
        assert await execute.recover_stuck(session, later, CFG) == 1
        await session.commit()
    rows = [await reload(db_session, row) for row in (first, second)]
    assert sorted(row.status for row in rows) == ["executed", "failed"]
    assert len(fake.reported) == 1 and await told(db_session) == ["failed"]


async def test_the_sweep_passes_over_a_write_being_finished_right_now(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正在记成已执行的那张不等也不碰，别的失联的照样收尾。"""
    finishing, stuck, fake = await two_stuck(db_session, monkeypatch)
    later = utcnow() + execute.STUCK_AFTER + timedelta(minutes=1)
    async with uncommitted(db_engine) as first:
        await first.execute(
            text("UPDATE assistant_approvals SET status = 'executed' WHERE id = :id"),
            {"id": finishing.id},
        )
        closed, waited = await meanwhile(
            db_engine, first, lambda session: execute.recover_stuck(session, later, CFG)
        )
    assert (closed, waited) == (1, False)
    assert (await reload(db_session, finishing)).status == "executed"
    assert (await reload(db_session, stuck)).status == "failed"
    assert fake.reported == [(stuck.approval_id, "failed", NOT_STARTED)]


# 一轮里的飞书写 ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("turn", "status"), [(away, "pending_approval"), (present, "pending_confirmation")]
)
async def test_two_writes_staged_at_once_are_both_in_the_batch(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    turn: Any,
    status: str,
) -> None:
    """一轮里同时调了两个写工具：两个都暂存下来，不会丢一个或报错。"""
    install(monkeypatch)
    _, _, scope = await turn(db_session)

    async def propose(session: AsyncSession, arguments: dict[str, Any]) -> Any:
        return await batch.propose(
            session,
            None,  # type: ignore[arg-type]
            scope,
            "feishu_reply_message",
            arguments,
            cfg=CFG,
            files=None,
        )

    async with uncommitted(db_engine) as first:
        assert (await propose(first, reply()))["pending"] == 1
        out, _ = await meanwhile(db_engine, first, lambda session: propose(session, second_reply()))
    assert (out["status"], out["pending"]) == (status, 2)
    items = (await state_of(db_session)).state["items"]
    assert [item["calls"][0]["arguments"]["uuid"] for item in items] == ["u1", "u2"]


async def another_turn(session: AsyncSession, scope: Scope) -> Scope:
    """所有者在同一个私聊里又发来一条，开的另一轮。"""
    said = scope.event
    assert said is not None
    event = InboundEvent(
        bot_id=said.bot_id,
        platform=said.platform,
        platform_msg_id=str(uuid.uuid4()),
        kind=said.kind,
        chat_type=said.chat_type,
        chat_id=said.chat_id,
        sender_platform_user_id=said.sender_platform_user_id,
        sender_open_id=said.sender_open_id,
        payload=said.payload,
        reply_context=said.reply_context,
    )
    session.add(event)
    await session.flush()
    task = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=scope.bot.id,
            kind="chat",
            user_id=scope.user_id,
            session_key=scope.task.session_key,
            inbound_event_id=event.id,
            payload={},
        ),
    )
    assert isinstance(task, Task)
    await session.commit()
    return replace(scope, task=task, event=event)


async def test_each_dropped_batch_is_mentioned_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """收尾重来、清理任务再经过都不重复说；另一轮作废的那批另说一句。"""
    install(monkeypatch)
    _, _, scope = await present(db_session)
    await stage(db_session, scope, reply())
    for _ in range(2):
        assert await release(db_engine, scope, send=False) is None
    assert len(await cards(db_session)) == 1
    async with uncommitted(db_engine) as session:
        assert await systems_confirm.sweep(session, utcnow() + timedelta(days=2)) == 1
        await session.commit()
    assert len(await cards(db_session)) == 1
    later = await another_turn(db_session, scope)
    await stage(db_session, later, reply())
    assert await release(db_engine, later, send=False) is None
    assert len(await cards(db_session)) == 2


async def test_a_batch_dropped_with_nobody_there_is_reported_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无人在场的一轮没有卡可发，记进待汇报：收尾重来、清理经过都不再添一条。"""
    install(monkeypatch)
    _, _, scope = await away(db_session)
    await stage(db_session, scope, reply())
    for _ in range(2):
        assert await release(db_engine, scope, send=False) is None
    async with uncommitted(db_engine) as session:
        assert await systems_confirm.sweep(session, utcnow() + timedelta(days=2)) == 1
        await session.commit()
    assert len(list(await db_session.scalars(select(AssistantReport.id)))) == 1


# 「处理中」表情 ----------------------------------------------------------------------------------


async def test_a_mark_lifted_by_two_calls_at_once_is_lifted_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _ = install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)

    async def lift(session: AsyncSession) -> dict[str, Any]:
        return await marks.mark(session, None, scope, "om_2", done=True)  # type: ignore[arg-type]

    await marks.mark(db_session, None, scope, "om_2", done=False)  # type: ignore[arg-type]
    await db_session.commit()
    feishu.writes.clear()
    async with uncommitted(db_engine) as first:
        assert await lift(first) == {"status": "unmarked"}
        out, _ = await meanwhile(db_engine, first, lift)
    assert out == {"status": "not_marked"}
    assert [method for method, _, _ in feishu.writes] == ["DELETE"]


async def test_marking_twice_at_once_leaves_one_reaction(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu, _ = install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)

    async def put(session: AsyncSession) -> dict[str, Any]:
        return await marks.mark(session, None, scope, "om_2", done=False)  # type: ignore[arg-type]

    async with uncommitted(db_engine) as first:
        assert await put(first) == {"status": "marked"}
        out, _ = await meanwhile(db_engine, first, put)
    assert out == {"status": "marked"}
    assert [method for method, _, _ in feishu.writes] == ["POST"]
    assert list(await db_session.scalars(select(AssistantMark.message_id))) == ["om_2"]


async def test_marking_again_while_the_mark_is_being_lifted_puts_it_back(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不能照着马上要撤掉的那一个说「已标记」，结果消息上什么都没有。"""
    feishu, _ = install(monkeypatch)
    _, _, scope = await assistant_turn(db_session)

    async def put(session: AsyncSession) -> dict[str, Any]:
        return await marks.mark(session, None, scope, "om_2", done=False)  # type: ignore[arg-type]

    await put(db_session)
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        await marks.mark(first, None, scope, "om_2", done=True)  # type: ignore[arg-type]
        out, _ = await meanwhile(db_engine, first, put)
    assert out == {"status": "marked"}
    assert [method for method, _, _ in feishu.writes] == ["POST", "DELETE", "POST"]
    assert list(await db_session.scalars(select(AssistantMark.message_id))) == ["om_2"]


async def test_two_sweeps_at_once_share_the_marks_to_lift(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """另一处正在撤的那个不等也不再撤一次，剩下的照样撤。"""
    install(monkeypatch)
    bot, _, _ = await assistant_turn(db_session)
    start = utcnow() - timedelta(minutes=30)
    db_session.add_all(
        AssistantMark(
            bot_id=bot.id,
            message_id=mid,
            chat_id="oc_li",
            reaction_id=f"r_{mid}",
            task_id=-1,
            created_at=start + timedelta(minutes=n),
        )
        for n, mid in enumerate(("om_a", "om_b"))
    )
    await db_session.commit()
    mine, theirs = Reactions(), Reactions()
    async with uncommitted(db_engine) as first:
        with monkeypatch.context() as patch:
            patch.setattr(marks, "RELEASE_BATCH", 1)
            assert await marks.release_due(first, theirs, bot.id) == 1
        released, waited = await meanwhile(
            db_engine, first, lambda session: marks.release_due(session, mine, bot.id)
        )
    assert (released, waited) == (1, False)
    assert (theirs.deleted, mine.deleted) == (["om_a"], ["om_b"])
    assert list(await db_session.scalars(select(AssistantMark.message_id))) == []
