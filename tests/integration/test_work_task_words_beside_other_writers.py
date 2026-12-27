"""人改口、撤回消息、上一轮断了要重来，正碰上别处在改同一件事：按最新的情况办，不重复、不丢话。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from coreman.core.db.models import InboundEvent, OutboxItem, Task, WorkTask, WorkTaskMessage
from coreman.core.db.session import make_session_factory
from coreman.core.work_tasks import sources, turns
from coreman.runtime.scheduler import reaper
from tests.integration.test_group_observe import CHAT
from tests.integration.test_work_task_notice import _notice, _submit
from tests.integration.test_work_task_notice import _resumed as _resumed_turns
from tests.integration.test_work_task_progress import _setup as _group_task
from tests.integration.test_work_task_recover import (
    BASE,
    SAID,
    _asked,
    _begin,
    _lead_waits,
)
from tests.integration.test_work_task_ship_beside_other_writers import being_changed
from tests.integration.test_work_task_sources import (
    CIPHER,
    _more,
    _probe,
    _queued,
    _setup,
)
from tests.integration.test_work_task_stuck import _queued as _queued_turns


async def test_a_change_sent_just_as_the_work_is_delivered_is_refused(db_engine, db_session):
    """先定下的事他要改，这一刻正在交付：告诉他改不了，不当成改好了。"""
    lead, _, _, root = await _group_task(db_session)
    child, item = await _notice(db_session, root, lead)
    async with (
        make_session_factory(db_engine)() as clicking,
        being_changed(db_engine, WorkTask, root.id, status="review"),
    ):
        # 这次处理前面已经读过这件事，读到的还没交付。
        read = await clicking.get(WorkTask, root.id)
        assert read is not None and read.status != "review"
        assert await _submit(clicking, lead, item, picks={"q1": "b"}) == "stale"
    await db_session.refresh(child)
    assert child.ask is not None and await _resumed_turns(db_session, root) == []


# ---- 撤回 ----


async def _cards(db_session) -> list[OutboxItem]:
    return list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.payload["card"].astext.contains("还要继续吗"))
        )
    )


def _sent_again(origin: InboundEvent, at: datetime) -> InboundEvent:
    """他把话改了改，又发了一条。"""
    return InboundEvent(
        bot_id=origin.bot_id,
        platform="feishu",
        platform_msg_id="om_new",
        kind="message",
        chat_type="group",
        chat_id=CHAT,
        sender_platform_user_id="u1",
        sender_open_id="ou_u1",
        payload={"parts": [{"type": "text", "text": "查一下上周的退款率"}]},
        reply_context={"chat_id": CHAT, "message_id": "om_new"},
        received_at=at,
    )


async def test_each_recalled_message_is_asked_about_once(db_session, monkeypatch):
    """同一条撤回复盘两遍只问一次；撤回的是两条，两条都问。"""
    now = datetime.now(UTC)
    row, origin, _ = await _setup(db_session, now)
    await _more(db_session, row, origin, now, 1)
    _probe(monkeypatch, sources.Probe(True, False, ""))
    await sources.tick(db_session, now, CIPHER, "")
    for _ in range(2):
        await sources.tick(db_session, now + timedelta(minutes=6), CIPHER, "")
        marks = await db_session.scalars(
            select(WorkTaskMessage).execution_options(populate_existing=True)
        )
        for mark in marks:
            assert mark.state == "asked"
            mark.state = "recalled"
        await db_session.commit()
    asked = [str(item.payload["card"]) for item in await _cards(db_session)]
    assert len(asked) == 2
    assert sum("查一下上周退货率" in card for card in asked) == 1
    assert sum("补充 0" in card for card in asked) == 1


async def test_a_late_reading_does_not_hide_what_he_sent_again(db_session, db_engine, monkeypatch):
    """读到的还是撤回之前的样子，这期间撤回已经记下了：不改「最后看到它还在」的时刻，
    他撤回后重发的那条才认得出来。"""
    now = datetime.now(UTC)
    row, origin, worker = await _setup(db_session, now)

    async def outdated(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        async with make_session_factory(db_engine)() as other:
            root = await other.get(WorkTask, row.id, with_for_update=True)
            mark = await other.scalar(select(WorkTaskMessage))
            await sources.recalled(other, root, mark, now - timedelta(seconds=40), "")
            other.add(_sent_again(origin, now - timedelta(seconds=20)))
            await other.commit()
        return sources.Probe(False, False, "查一下上周退货率")

    monkeypatch.setattr(sources, "probe", outdated)
    await sources.tick(db_session, now, CIPHER, "")
    _probe(monkeypatch, None)
    await sources.tick(db_session, now + timedelta(minutes=6), CIPHER, "")
    (turn,) = await _queued(db_session, worker)
    assert "退款率" in turn.payload["work_note"]
    assert await _cards(db_session) == []


async def test_what_he_sent_again_is_found_although_reading_failed_once(db_session, monkeypatch):
    """撤回重发之后那一次正好没读到：没读到不算看到它还在，重发的照样认得出来。"""
    now = datetime.now(UTC)
    _, origin, worker = await _setup(db_session, now)
    db_session.add(_sent_again(origin, now - timedelta(seconds=20)))
    await db_session.commit()
    _probe(monkeypatch, None)
    await sources.tick(db_session, now, CIPHER, "")
    _probe(monkeypatch, sources.Probe(True, False, ""))
    await sources.tick(db_session, now + timedelta(minutes=2), CIPHER, "")
    await sources.tick(db_session, now + timedelta(minutes=8), CIPHER, "")
    (turn,) = await _queued(db_session, worker)
    assert "退款率" in turn.payload["work_note"]
    assert await _cards(db_session) == []


# ---- 断了重来 ----


async def test_words_are_not_put_into_a_turn_being_picked_up(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """后面那一轮正被工作进程领走：并进去它也看不到，不等它，另排一轮把话交出去。"""
    _, _, _, bob, row, _ = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row, keep=True)
    later = await _asked(db_session, row, bob, "标题也改")
    now = datetime.now(UTC)
    turn.claimed_at = turn.heartbeat_at = now - timedelta(minutes=5)
    await db_session.commit()
    async with (
        make_session_factory(db_engine)() as reaping,
        being_changed(
            db_engine, Task, later.id, status="claimed", claimed_at=now, heartbeat_at=now
        ) as other,
    ):
        assert await reaper.reap_lost_tasks(reaping, now, base_url=BASE) == 1
        await reaping.commit()
    assert not other.waited
    await db_session.refresh(later)
    assert later.status == "claimed" and SAID not in later.payload["work_note"]
    (again,) = await _queued_turns(db_session, row)
    assert SAID in again.payload["work_note"]


async def test_words_are_not_put_into_a_turn_already_picked_up(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """后面那一轮已经被领走了：话另排一轮，不写进它看不到的地方。"""
    _, _, _, bob, row, _ = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row, keep=True)
    later = await _asked(db_session, row, bob, "标题也改")
    now = datetime.now(UTC)
    turn.claimed_at = turn.heartbeat_at = now - timedelta(minutes=5)
    later.status, later.claimed_at, later.heartbeat_at = "claimed", now, now
    await db_session.commit()
    assert await reaper.reap_lost_tasks(db_session, now, base_url=BASE) == 1
    await db_session.commit()
    await db_session.refresh(later)
    assert SAID not in later.payload["work_note"]
    (again,) = await _queued_turns(db_session, row)
    assert SAID in again.payload["work_note"]


async def test_each_lost_turn_is_queued_again_only_once(db_session, monkeypatch):
    _, _, _, bob, row, _ = await _lead_waits(db_session, monkeypatch)
    lost = []
    for said in (SAID, "标题也改"):
        await _asked(db_session, row, bob, said)
        turn = await _begin(db_session, row, keep=True)
        turn.status = "failed"
        lost.append(turn)
    await db_session.commit()
    made = [
        await turns.again(db_session, row, turn, head=turns.INTERRUPTED)
        for turn in (lost[0], lost[0], lost[1])
    ]
    await db_session.commit()
    assert made == [True, False, True]
    first, second = await _queued_turns(db_session, row)
    assert SAID in first.payload["work_note"] and "标题也改" in second.payload["work_note"]
    # 重排的那一轮又断了：再排一次，话还在。
    first.status = "failed"
    await db_session.commit()
    assert await turns.again(db_session, row, first, head=turns.INTERRUPTED)
    await db_session.commit()
    assert SAID in (await _queued_turns(db_session, row))[-1].payload["work_note"]
