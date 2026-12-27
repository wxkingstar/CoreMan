"""员工之间协作的一轮排队期间情况变了：开跑前复核，不以原提问人的身份去做，并当场收尾说明。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from coreman.core.bus import tasks
from coreman.core.chat import bot_collaboration as service
from coreman.core.db.models import (
    BotAllowedUser,
    BotCollaboration,
    OutboxItem,
    RelayServer,
    Task,
)
from coreman.core.db.session import make_session_factory
from tests.integration.test_api_tasks import _claim, _run
from tests.integration.test_bot_collaboration import receipt, setup

PHASES = ("helper", "resume")


async def _delivered(session, outbox_id, message_id):  # type: ignore[no-untyped-def]
    item = await session.get(OutboxItem, outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": message_id}
    item.status = "sent"
    await session.flush()


async def _turn(session, phase):  # type: ignore[no-untyped-def]
    """协作走到 `phase` 那一轮：排好、已被认领，还没开跑。返回（作答员工，协作，这一轮）。"""
    a, b, _, route, task, row = await setup(session)
    await tasks.finish(session, task.id, status="succeeded")
    await service.send_message(session, row, route)
    await _delivered(session, row.request_outbox_id, "request")
    await receipt(session, b, mid="request", union="ua")
    assert await service.tick(session, datetime.now(UTC)) == 1
    if phase == "resume":
        await tasks.finish(session, row.helper_task_id, status="succeeded")
        row.response = "可用 62 件"
        await service.send_message(session, row, route, response=True)
        await _delivered(session, row.response_outbox_id, "reply")
        await receipt(session, a, mid="reply", union="ub", parent="request")
        assert await service.tick(session, datetime.now(UTC)) == 1
    await session.commit()
    turn = await _claim(session)
    assert turn.payload["collaboration_phase"] == phase
    return b, row, turn


async def _outcome(session, row, turn):  # type: ignore[no-untyped-def]
    """（协作状态，协作原因，这一轮的状态，错误码）。"""
    row = await session.get(BotCollaboration, row.id, populate_existing=True)
    done = await session.get(Task, turn.id, populate_existing=True)
    return row.status, row.error, done.status, done.error_code


async def _closing(session, row) -> list[str]:  # type: ignore[no-untyped-def]
    """协作收尾时在群里说的话。"""
    items = await session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"collaboration:{row.id}:closed")
    )
    return [item.payload["text"] for item in items]


@pytest.mark.parametrize("phase", PHASES)
async def test_expired_collaboration_turn_is_not_run(db_engine, db_session, phase):
    _, row, turn = await _turn(db_session, phase)
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    fake = await _run(db_engine, turn)
    assert fake.requests == []
    _, _, *ended = await _outcome(db_session, row, turn)
    assert ended == ["cancelled", "collaboration_inactive"]
    # 协作本身由巡检按超时收尾，群里只说一次。
    await service.tick(db_session, datetime.now(UTC))
    await db_session.commit()
    assert (await _outcome(db_session, row, turn))[0] == "timed_out"
    assert await _closing(db_session, row) == [
        "本次协作已停止：等待协作伙伴反馈超时。未获得完整反馈，不能给出完成结论。"
    ]


async def _blocked_by(factory, holder_pid):  # type: ignore[no-untyped-def]
    """等到有别的连接在等 `holder_pid` 手里的锁。"""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity WHERE :holder = ANY(pg_blocking_pids(pid))"
    )
    async with factory() as probe:
        while not await probe.scalar(waiting, {"holder": holder_pid}):
            await probe.rollback()
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("phase", PHASES)
async def test_turn_waits_for_a_collaboration_being_stopped_and_is_not_run(
    db_engine, db_session, phase
):
    _, row, turn = await _turn(db_session, phase)
    factory = make_session_factory(db_engine)
    async with factory() as stopper:
        # 提问人正在叫停：锁住了这条协作，还没写完。
        held = await stopper.get(BotCollaboration, row.id, with_for_update=True)
        pid = await stopper.scalar(text("SELECT pg_backend_pid()"))
        running = asyncio.create_task(_run(db_engine, turn))
        try:
            await asyncio.wait_for(_blocked_by(factory, pid), 10)
            assert not running.done()
            await service.close(stopper, held, "cancelled", "提问人已停止")
            await stopper.commit()
            fake = await asyncio.wait_for(running, 10)
        finally:
            running.cancel()
    assert fake.requests == []
    assert await _outcome(db_session, row, turn) == (
        "cancelled",
        "提问人已停止",
        "cancelled",
        "collaboration_inactive",
    )
    assert len(await _closing(db_session, row)) == 1


async def test_turn_that_no_longer_belongs_to_the_collaboration_is_not_run(db_engine, db_session):
    _, row, turn = await _turn(db_session, "helper")
    # 协作记的是另一条任务：手里这条不能再替它作答，协作本身不动。
    row.helper_task_id = row.source_task_id
    await db_session.commit()
    fake = await _run(db_engine, turn)
    assert fake.requests == []
    assert await _outcome(db_session, row, turn) == (
        "helper_running",
        None,
        "cancelled",
        "collaboration_inactive",
    )


@pytest.mark.parametrize("phase", PHASES)
async def test_collaboration_ends_when_the_asker_may_no_longer_use_the_partner(
    db_engine, db_session, phase
):
    b, row, turn = await _turn(db_session, phase)
    # 作答员工改成只给别人用。
    db_session.add(BotAllowedUser(bot_id=b.id, user_id=b.created_by))
    await db_session.commit()
    fake = await _run(db_engine, turn)
    assert fake.requests == []
    # 当场收尾，不留给巡检。
    status, _, *ended = await _outcome(db_session, row, turn)
    assert status == "cancelled"
    assert ended == ["cancelled", "collaboration_permission_changed"]
    (said,) = await _closing(db_session, row)
    assert said.startswith("本次协作已停止：") and "不能给出完成结论" in said


@pytest.mark.parametrize("phase", PHASES)
async def test_collaboration_fails_when_the_runtime_of_the_turn_is_gone(
    db_engine, db_session, phase
):
    b, row, turn = await _turn(db_session, phase)
    (await db_session.get(RelayServer, b.relay_server_id)).is_active = False
    await db_session.commit()
    fake = await _run(db_engine, turn)
    assert fake.requests == []
    assert await _outcome(db_session, row, turn) == (
        "failed",
        "协作机器人运行时不可用",
        "failed",
        "relay_unavailable",
    )
    assert await _closing(db_session, row) == [
        "本次协作已停止：协作机器人运行时不可用。未获得完整反馈，不能给出完成结论。"
    ]
