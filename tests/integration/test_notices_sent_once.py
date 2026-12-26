"""说明、终稿和选项卡各只发一次：同一步重做、网关和 worker 抢着发都不重复，换一轮照常另发。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from coreman.core.api_tasks import service as api_tasks
from coreman.core.assistants.session import SealedSession
from coreman.core.bus import streams, tasks
from coreman.core.chat import group_observe
from coreman.core.db import outage
from coreman.core.db.models import OutboxItem, Task
from coreman.core.i18n.messages import msg
from coreman.runtime.gateway_wecom.pusher import StreamPusher
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_api_task_clients as api_client
from tests.integration import test_group_observe, worker_helpers
from tests.integration.test_api_tasks import _claim, _trigger_sent
from tests.integration.test_auto_switch_turns import reclaim, scene, sent, task_row
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.test_turn_finish_races import about_to_finish
from tests.integration.worker_helpers import seed_bot


async def test_an_interjection_says_it_is_looking_once_when_the_save_answer_is_lost(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """「我看一下」已经存进库、连接在回执前断了：平台会重做这一步，群里仍只有一句。"""
    lost: list[str] = []

    class Unlucky(SealedSession):
        async def commit(self) -> None:
            said = await self.scalar(
                select(OutboxItem.id).where(OutboxItem.payload["text"].astext == msg("observe_ack"))
            )
            await super().commit()
            if said is not None and not lost:
                lost.append("observe_ack")
                raise asyncpg.ConnectionDoesNotExistError("connection was closed")

    def factory(engine: AsyncEngine) -> async_sessionmaker[Any]:
        return async_sessionmaker(engine, class_=Unlucky, expire_on_commit=False)

    monkeypatch.setattr(worker_helpers, "make_session_factory", factory)
    monkeypatch.setattr(outage, "_FIRST_DELAY", 0)
    monkeypatch.setattr(group_observe, "INTERJECT_ACK_SECONDS", 0)
    _, stream, _, _ = await test_group_observe._interjection_turn(
        db_engine, db_session, "normal", monkeypatch
    )
    assert lost == ["observe_ack"] and stream.final_text.startswith("你好，世界")
    assert (await sent(db_session)).count(msg("observe_ack")) == 1

    # 换一轮插话照常另说一句，不会被前面那句挡住。
    before = await db_session.get(Task, stream.task_id)
    assert before is not None
    again = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=before.bot_id,
            kind="chat",
            session_key=before.session_key,
            inbound_event_id=before.inbound_event_id,
            dedupe_key="another-interjection",
            payload=before.payload,
        ),
    )
    assert again is not None
    await db_session.commit()
    await run(db_engine, await reclaim(db_session, again.id), FakeRelay("normal"))
    assert (await sent(db_session)).count(msg("observe_ack")) == 2


async def test_waiting_for_quota_and_giving_up_are_each_said_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    task = await chat_task(db_session, bot, "你好")
    fake = FakeRelay("normal")
    await run(db_engine, task, fake)
    [waiting] = await sent(db_session)
    assert waiting.endswith("不用重发")

    # 等过了上限，再轮到它时放弃：要另说一句，不能被前面那句挡住。
    row = await task_row(db_session, task.id)
    since = datetime.now(UTC) - timedelta(days=7, minutes=1)
    row.payload = {**row.payload, "quota_wait_since": since.isoformat()}
    await db_session.commit()
    last = await reclaim(db_session, task.id)
    # 同一次认领做了两遍（例如上一遍的结果没能确认）：放弃的话也只说一遍。
    for _ in range(2):
        await run(db_engine, last, fake)
        assert await sent(db_session) == [waiting, msg("auto_switch_wait_expired")]
    assert fake.requests == []


async def test_a_rerun_that_hits_the_limit_again_is_queued_once_more(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """业务系统的任务重跑时又撞额度：再排一轮、说明在等，不能当成已经排过而就此放弃。"""
    _, _, client = await api_client._setup(db_session)
    row, _ = await api_client._create(db_session, client)
    await _trigger_sent(db_session, row)
    first = await _claim(db_session)
    seen = [first.id]
    current = first
    for _ in range(2):
        await run(db_engine, current, FakeRelay("rate_limit"))
        await db_session.refresh(row)
        assert row.task_id is not None and row.task_id not in seen
        assert (await api_tasks.view(db_session, row))["status"] == "waiting_quota"
        assert "已排队" in ((await stream_of(db_session, current.id)).final_text or "")
        seen.append(row.task_id)
        current = await reclaim(db_session, row.task_id)


async def test_the_gateway_and_the_worker_both_sending_leaves_one_answer_and_one_card(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """收尾前网关把流交了出来：worker 自己推终稿和选项卡，网关再补发一遍也不重复。"""
    bot, _, _ = await seed_bot(db_session)
    gateway = StreamPusher(SimpleNamespace(bot=bot))  # type: ignore[arg-type]
    for asker in ("zs", "ls"):
        task = await chat_task(db_session, bot, "帮我选", sender=asker)
        async with about_to_finish(db_engine, task, "ask_user") as (handler, _):
            assert await streams.switch_to_proactive(db_session, task.id, state={"offset": 0})
            await db_session.commit()
            handler.go.set()
        await gateway.deliver_final(db_session, task.id, offset=0)
        await db_session.commit()
        items = await db_session.scalars(
            select(OutboxItem)
            .where(OutboxItem.target["chat_id"].astext == asker)
            .order_by(OutboxItem.id)
        )
        # 先正文、后选项卡；另一个人的那一份照常另发。
        assert [sorted(item.payload) for item in items] == [["markdown"], ["card"]]
