"""「给我的建议」的并发：同时点两次只排一份；结果回来时这一份已经不归自己了就丢掉。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from coreman.core import usage_advice
from coreman.core.db.models import OutboxItem, UsageAdvice
from coreman.core.db.session import make_session_factory
from coreman.core.kb import rounds
from tests.api.conftest import login_existing
from tests.integration.test_usage_advice import REPORT, seed

LATE = {**REPORT, "headline": "晚到的旧结果"}


async def _someone_waits_on_a_lock(factory) -> None:  # type: ignore[no-untyped-def]
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with factory() as probe:
        while not await probe.scalar(waiting):
            await probe.rollback()
            await asyncio.sleep(0.01)


async def test_two_clicks_at_once_queue_one(client, db_session, db_engine):
    user = await seed(db_session)
    await login_existing(client, db_session, user)
    factory = make_session_factory(db_engine)
    async with factory() as first:
        # 第一次点击已经写入、还没提交：第二次查不到它，照样去插入，卡在「一人一份」的索引上。
        first.add(UsageAdvice(user_id=user.id))
        await first.flush()
        second = asyncio.create_task(client.post("/api/me/advice"))
        try:
            await asyncio.wait_for(_someone_waits_on_a_lock(factory), 5)
            assert not second.done()
            await first.commit()
            response = await asyncio.wait_for(second, 5)
        finally:
            second.cancel()
    # 本人看到的是「正在生成」，不是一条冲突报错。
    assert response.status_code == 202, response.text
    assert response.json()["data"]["status"] == "pending"
    assert await db_session.scalar(select(func.count()).select_from(UsageAdvice)) == 1


class Rounds:
    """假模型：第一次生成等到放行才交旧结果，之后的生成等到放行交新结果。"""

    def __init__(self) -> None:
        self.started = [asyncio.Event(), asyncio.Event()]
        self.release = [asyncio.Event(), asyncio.Event()]
        self.calls = 0

    async def run_round(self, backend, **_):  # type: ignore[no-untyped-def]
        turn, self.calls = self.calls, self.calls + 1
        self.started[turn].set()
        await self.release[turn].wait()
        return json.dumps((LATE, REPORT)[turn], ensure_ascii=False)


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Rounds:
    async def can_purge(relay) -> bool:  # type: ignore[no-untyped-def]
        return True

    fake = Rounds()
    monkeypatch.setattr(rounds, "run_round", fake.run_round)
    monkeypatch.setattr(rounds, "can_purge", can_purge)
    return fake


def _generate(db_engine, at: datetime) -> asyncio.Task[str | None]:  # type: ignore[no-untyped-def]
    factory = make_session_factory(db_engine)
    return asyncio.create_task(usage_advice.run_one(factory, "https://example.com", at))


async def _outcome(db_session):  # type: ignore[no-untyped-def]
    """这一份现在的状态、内容，以及发给本人的通知条数。"""
    row = (await db_session.execute(select(UsageAdvice.status, UsageAdvice.report))).one()
    return *row, await db_session.scalar(select(func.count()).select_from(OutboxItem))


async def test_a_late_result_does_not_replace_the_retry(db_session, db_engine, model):
    user = await seed(db_session)
    db_session.add(UsageAdvice(user_id=user.id))
    await db_session.commit()
    now = datetime.now(UTC)
    async with asyncio.timeout(10):
        slow = _generate(db_engine, now)
        await model.started[0].wait()
        # 太久没结束，被当成中断重新领走；重跑还没完，旧的那次才回来。
        retry = _generate(db_engine, now + usage_advice.STALE + timedelta(minutes=1))
        await model.started[1].wait()
        model.release[0].set()
        assert await slow is None
        assert await _outcome(db_session) == ("running", None, 0)
        model.release[1].set()
        assert await retry == "done"
    assert await _outcome(db_session) == ("done", REPORT, 1)


async def test_a_late_result_does_not_revive_a_failed_request(db_session, db_engine, model):
    user = await seed(db_session)
    db_session.add(UsageAdvice(user_id=user.id, attempts=usage_advice.MAX_ATTEMPTS - 1))
    await db_session.commit()
    now = datetime.now(UTC)
    async with asyncio.timeout(10):
        slow = _generate(db_engine, now)
        await model.started[0].wait()
        # 次数用完，中断的这一份已经记成失败，本人可以重新请求了。
        assert await _generate(db_engine, now + usage_advice.STALE + timedelta(minutes=1)) is None
        assert await _outcome(db_session) == ("failed", None, 0)
        model.release[0].set()
        assert await slow is None
    assert await _outcome(db_session) == ("failed", None, 0)
