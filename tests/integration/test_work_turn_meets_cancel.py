"""员工刚要开始做一轮，任务正被人取消：两边不互相等死，取消成立，这一轮不做。"""

from __future__ import annotations

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import User, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.work_tasks import service, stop
from tests.integration.lockstep import TIMEOUT, waiting_on_locks
from tests.integration.test_work_task_recover import _claimed
from tests.integration.test_work_task_stuck import _fresh, _started
from tests.integration.test_work_turn_outcomes import _handled


async def test_a_turn_starting_as_its_task_is_cancelled_gives_way(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, row, _, alice, *_ = await _started(db_session)
    turn = await _claimed(db_session)
    assert turn is not None
    async with asyncio.timeout(TIMEOUT), make_session_factory(db_engine)() as other:
        # 取消先锁它的几轮，再锁任务；这一轮此刻开始，要停在自己那一行上，不能先占着任务。
        await stop.lock_turns(other, row.code)
        starting = asyncio.create_task(_handled(db_engine, db_session, turn))
        try:
            await waiting_on_locks(db_engine, [starting])
            await other.execute(text("SET LOCAL lock_timeout = '500ms'"))
            task = await other.get(WorkTask, row.id, with_for_update=True)
            person = await other.get(User, alice.id)
            assert task is not None and person is not None
            await service.cancel(other, task, person, "不做了")
            await other.commit()
            relay = await starting
        finally:
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)
    assert relay.requests == []
    assert turn.status == "cancelled"
    assert (await _fresh(db_session, row)).status == "cancelled"
