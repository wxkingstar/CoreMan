"""牵头的调度员把补充转给正在做的子任务：送进它正在跑的那一轮；没看到就接着跑一轮照着改。"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, update

from coreman.core.bus import tasks
from coreman.core.db.models import RelayServer, RuntimeNode, Task, WorkTask, WorkTaskEvent
from coreman.runtime.worker.chat import steering
from tests.integration.test_busy_merge import _claim
from tests.integration.test_chat_handler import run
from tests.integration.test_steering import SteerRelay
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use

NOTE = "导出按钮改成蓝色"


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(steering, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(steering, "RETRY_SECONDS", 0.02)
    monkeypatch.setattr(steering, "NOTICE_SECONDS", 0.0)


async def _working(db_session, monkeypatch, *, able: bool = True):
    """派了一件子任务，它的一轮排上了；`able`：它的节点能中途插话。"""
    lead, _cipher, _alice, _bob, staff, turn, _fake, row = await _group(db_session, monkeypatch)
    helper = staff[0]
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {"title": "改导出", "brief": "加按钮", "assignee": {"type": "bot", "id": str(helper.id)}},
    )
    assert made.get("code"), made
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    await _finish_runs(db_session, row)
    child = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == row.id))
    relay = await db_session.get(RelayServer, helper.relay_server_id)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    node.capabilities = {
        **node.capabilities,
        relay.model_provider: {
            **node.capabilities.get(relay.model_provider, {}),
            "turn_steer_v1": able,
        },
    }
    await db_session.commit()
    pass_on = lambda note=NOTE: _use(  # noqa: E731
        db_session, row, lead, turn, "restart_task", {"code": child.code, "note": note}
    )
    return child, pass_on


async def _started(db_engine, db_session, child, relay):
    await db_session.execute(
        update(Task).where(Task.session_key != f"work:{child.code}").values(status="succeeded")
    )
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.session_key == f"work:{child.code}"
    job = asyncio.create_task(run(db_engine, claimed, relay))
    await asyncio.wait_for(relay.streaming.wait(), 10)
    await db_session.refresh(child)
    return claimed, job


async def _notes(db_session, child) -> list[Task]:
    rows = await db_session.scalars(
        select(Task)
        .where(Task.session_key == f"work:{child.code}")
        .order_by(Task.id)
        .execution_options(populate_existing=True)
    )
    return [t for t in rows if t.payload.get("work_trigger") == "lead_note"]


async def test_a_note_joins_the_running_turn(db_engine, db_session, monkeypatch):
    child, pass_on = await _working(db_session, monkeypatch)
    relay = SteerRelay(wait=1)
    claimed, job = await _started(db_engine, db_session, child, relay)
    said = await pass_on()
    assert said["ok"] and "做完手上这一步就会看到" in said["next"]
    await db_session.commit()
    await db_session.refresh(child)
    assert child.brief.startswith("加按钮") and NOTE in child.brief
    await asyncio.wait_for(job, 10)

    assert len(relay.steers) == 1 and NOTE in relay.steers[0]["text"]
    (note,) = await _notes(db_session, child)
    assert (note.status, note.error_code) == ("cancelled", "merged")
    assert note.result == {"merged_into": claimed.id}
    # 这一轮断了重来时补充还在；经过里看得到它看到了；没有另起一轮。
    head = await db_session.get(Task, claimed.id, populate_existing=True)
    assert NOTE in head.payload["work_note"]
    events = list(
        await db_session.scalars(
            select(WorkTaskEvent.human_text).where(WorkTaskEvent.work_task_id == child.id)
        )
    )
    assert f"已看到补充：{NOTE}" in events
    assert any("补充了要求" in text and NOTE in text for text in events)
    await db_session.refresh(child)
    assert (child.waiting_on or {}).get("kind") != "queue"
    assert len(relay.requests) == 1


async def test_a_note_not_read_gets_the_next_turn(db_engine, db_session, monkeypatch):
    child, pass_on = await _working(db_session, monkeypatch)
    relay = SteerRelay(reads=False)
    _claimed, job = await _started(db_engine, db_session, child, relay)
    await pass_on()
    await db_session.commit()
    await asyncio.wait_for(job, 10)
    (note,) = await _notes(db_session, child)
    assert note.status == "queued"
    await db_session.refresh(child)
    # 以后面那一轮为准：这一轮的结果先不算交付。
    assert child.status == "waiting" and child.waiting_on["kind"] == "queue"
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == note.id
    following = SteerRelay()
    following.release.set()
    await asyncio.wait_for(run(db_engine, claimed, following), 10)
    assert NOTE in str(following.requests[0])


async def test_a_node_that_cannot_says_so(db_engine, db_session, monkeypatch):
    child, pass_on = await _working(db_session, monkeypatch, able=False)
    relay = SteerRelay()
    _claimed, job = await _started(db_engine, db_session, child, relay)
    said = await pass_on()
    assert "这一轮做完就接着照补充改" in said["next"]
    await db_session.commit()
    await asyncio.sleep(0.2)
    relay.release.set()
    await asyncio.wait_for(job, 10)
    assert relay.steers == [] and (await _notes(db_session, child))[0].status == "queued"


async def test_before_it_starts_the_note_goes_into_the_waiting_turn(db_session, monkeypatch):
    child, pass_on = await _working(db_session, monkeypatch)
    said = await pass_on()
    assert "已经并进去" in said["next"], said
    assert await _notes(db_session, child) == []
    turns = list(
        await db_session.scalars(select(Task).where(Task.session_key == f"work:{child.code}"))
    )
    assert len(turns) == 1 and NOTE in turns[0].payload["work_note"]
    assert "steer" not in turns[0].payload


async def test_two_notes_stay_apart(db_engine, db_session, monkeypatch):
    """送出去的一句不能再变：后来的另排，不并进它。"""
    child, pass_on = await _working(db_session, monkeypatch)
    relay = SteerRelay(wait=2)
    _claimed, job = await _started(db_engine, db_session, child, relay)
    await pass_on()
    await pass_on("文案也改一下")
    await db_session.commit()
    await asyncio.wait_for(job, 10)
    assert ["文案" in s["text"] for s in relay.steers] == [False, True]
    assert [n.error_code for n in await _notes(db_session, child)] == ["merged", "merged"]


async def test_what_cannot_be_passed_on(db_session, monkeypatch):
    child, pass_on = await _working(db_session, monkeypatch)
    refused = await pass_on("")
    assert "带 note 写明" in refused["message"]
    turn = await db_session.scalar(select(Task).where(Task.session_key == f"work:{child.code}"))
    turn.status, turn.payload = "running", {**turn.payload, "work_trigger": "approved"}
    await db_session.commit()
    refused = await pass_on()
    assert refused["error"] == "refused" and "已经批准的事" in refused["message"]
    assert await _notes(db_session, child) == []
    assert await tasks.get(db_session, turn.id) is not None
