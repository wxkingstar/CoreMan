"""卡在别人手里满一个工作日：11 点私聊告诉提需求的人，一天一张，同一件不天天说。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, WorkTaskEvent
from coreman.core.work_tasks import progress, service, stalled
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_waiting_digest import _ask, _todo

# 2099-12-02 是周三；北京时间 11:05。
WED = datetime(2099, 12, 2, 3, 5, tzinfo=UTC)
DAY = timedelta(days=1)


async def _asked_at(db_session, task, at: datetime) -> None:
    task.ask = {**task.ask, "created_at": at.isoformat()}
    await db_session.commit()


async def _cards(db_session) -> list[OutboxItem]:
    return list(
        await db_session.scalars(
            select(OutboxItem)
            .where(OutboxItem.dedupe_key.like("work-stalled:%"))
            .order_by(OutboxItem.id)
        )
    )


@pytest.fixture
async def asked(db_session, monkeypatch: pytest.MonkeyPatch):
    """carol 被问了一个问题，整件事是 alice 提的。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.requester_user_id = alice.id
    carol = await _person(db_session, "carol")
    task = await _ask(db_session, row, lead, turn, carol)
    await _asked_at(db_session, task, WED - DAY)
    return lead, alice, carol, turn, row, task


async def test_the_person_who_asked_hears_once_after_a_working_day(db_session, asked):
    lead, alice, carol, turn, row, task = asked
    # 还没满一个工作日、不在 11 点、周末都不发。
    assert await stalled.tick(db_session, WED - timedelta(minutes=10), BASE) == 0
    assert await stalled.tick(db_session, WED + timedelta(hours=2), BASE) == 0
    assert await stalled.tick(db_session, WED, BASE) == 1
    await db_session.commit()
    (item,) = await _cards(db_session)
    assert item.target == {"user_id": "ou_alice"}
    text = json.dumps(item.payload["card"], ensure_ascii=False)
    assert "在等carol回答" in text and "退货口径按哪个" in text and "停了 24 小时" in text
    assert f"/work-tasks/{task.code}" in text and f"/work-tasks/{row.code}" in text
    assert "平台不会自己换人" in text
    # 人没有被换掉，卡还在 carol 手上。
    assert task.ask["to_user_id"] == str(carol.id)
    assert await stalled.tick(db_session, WED + timedelta(minutes=5), BASE) == 0


async def test_it_is_said_again_only_after_five_more_working_days(db_session, asked):
    *_, task = asked
    assert await stalled.tick(db_session, WED, BASE) == 1
    told = await db_session.scalar(select(WorkTaskEvent).where(WorkTaskEvent.kind == stalled.KIND))
    told.created_at = WED
    await db_session.commit()
    for days in (1, 2, 3, 4, 5, 6):
        assert await stalled.tick(db_session, WED + days * DAY, BASE) == 0, days
    assert await stalled.tick(db_session, WED + 7 * DAY, BASE) == 1


async def test_a_weekend_is_not_a_working_day(db_session, asked):
    *_, task = asked
    friday = WED + 2 * DAY
    await _asked_at(db_session, task, friday + timedelta(hours=5))
    for days in (1, 2, 3):
        assert await stalled.tick(db_session, friday + days * DAY, BASE) == 0, days
    assert await stalled.tick(db_session, friday + 4 * DAY, BASE) == 1


async def test_his_own_and_paused_things_are_left_out(db_session, asked):
    lead, alice, carol, turn, row, task = asked
    # 问的就是提需求的人自己：他有自己的汇总卡。
    row.requester_user_id = carol.id
    await db_session.commit()
    assert await stalled.collect(db_session, WED) == {}
    row.requester_user_id = alice.id
    row.status, row.waiting_on = "waiting", {"kind": "paused", "human_text": "先放着"}
    await db_session.commit()
    assert progress.is_paused(row) and await stalled.collect(db_session, WED) == {}


async def test_someone_who_said_he_is_on_it_gets_five_days(db_session, asked):
    lead, alice, carol, turn, row, task = asked
    task.status, task.ask = "cancelled", None
    made = await _todo(db_session, row, lead, turn, carol)
    await service.answer(db_session, made, carol, ask_id=made.ask["id"], option="accept")
    assert made.ask["own"]
    made.ask = {**made.ask, "since": WED.isoformat()}
    await db_session.commit()
    assert await stalled.collect(db_session, WED + 6 * DAY) == {}
    ((who, ((one, _),)),) = (await stalled.collect(db_session, WED + 7 * DAY)).items()
    assert who == alice.id and one.row.id == made.id


async def test_several_go_on_one_card(db_session, asked):
    lead, alice, carol, turn, row, task = asked
    dave = await _person(db_session, "dave")
    other = await _ask(db_session, row, lead, turn, dave, "发哪个渠道？")
    await _asked_at(db_session, other, WED - 2 * DAY)
    assert await stalled.tick(db_session, WED, BASE) == 1
    text = json.dumps((await _cards(db_session))[0].payload["card"], ensure_ascii=False)
    assert "有 2 处卡在别人手里" in text
    assert text.index("发哪个渠道") < text.index("退货口径")
