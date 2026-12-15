"""任务回合暂存了业务系统写操作：收尾时停在等确认卡，不算交付。"""

from __future__ import annotations

from sqlalchemy import select

from coreman.core.db.models import InteractionState, WorkTaskEvent
from coreman.core.systems_catalog import confirm
from tests.integration.test_work_task_stuck import _fresh, _started
from tests.integration.test_work_task_wakeups import _settle, _turn


async def test_staged_writes_park_the_task_until_the_card_is_answered(db_session):
    bot, row, _, alice, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    db_session.add(
        InteractionState(
            bot_id=bot.id,
            kind=confirm.KIND,
            scope_key=str(turn.id),
            status="open",
            state={"user_id": str(alice.id), "count": 1},
        )
    )
    await db_session.flush()
    await _settle(db_session, row, bot, turn, f"{row.code} 完成：已改好", status="success")

    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "human"
    assert row.waiting_on["user_id"] == str(alice.id) and row.waiting_on["write_card"]
    assert "确认卡" in row.waiting_on["human_text"]
    said = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "need_confirm"
        )
    )
    assert said is not None


async def test_a_failed_turn_does_not_wait_on_its_dropped_writes(db_session):
    bot, row, _, alice, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    db_session.add(
        InteractionState(
            bot_id=bot.id,
            kind=confirm.KIND,
            scope_key=str(turn.id),
            status="open",
            state={"user_id": str(alice.id), "count": 1},
        )
    )
    await db_session.flush()
    await _settle(db_session, row, bot, turn, "连接出错", status="error")
    row = await _fresh(db_session, row)
    assert not (row.waiting_on or {}).get("write_card")
