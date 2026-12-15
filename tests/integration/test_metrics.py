from prometheus_client.parser import text_string_to_metric_families

from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.session import make_session_factory
from coreman.core.observability.metrics import render
from tests.integration.test_scheduler_reaper import _bot


async def test_metrics_aggregate_queue_without_message_or_user_labels(db_session, db_engine):
    bot = await _bot(db_session)
    await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", payload={"secret": "private-message"})
    )
    await db_session.commit()
    body = (await render(make_session_factory(db_engine))).decode()
    samples = {
        sample.name + str(sample.labels): sample.value
        for family in text_string_to_metric_families(body)
        for sample in family.samples
    }
    assert samples["coreman_tasks_queued{'lane': 'normal'}"] == 1
    assert samples["coreman_tasks_queued{'lane': 'fast'}"] == 0
    assert "private-message" not in body and str(bot.id) not in body


async def test_transaction_metrics_discard_rollback(db_session):
    from coreman.core.observability.metrics import after_commit

    calls = []
    after_commit(db_session, lambda: calls.append("committed"))
    await db_session.execute(__import__("sqlalchemy").text("SELECT 1"))
    await db_session.rollback()
    await db_session.execute(__import__("sqlalchemy").text("SELECT 1"))
    await db_session.commit()
    assert calls == []
    after_commit(db_session, lambda: calls.append("committed"))
    await db_session.execute(__import__("sqlalchemy").text("SELECT 1"))
    await db_session.commit()
    assert calls == ["committed"]


async def test_outbox_lag_ignores_the_received_emoji_watcher(db_session, db_engine):
    """「收到即打」的条目陪着排队的消息留在队列里，不是没发出去的投递，不能撑高投递延迟。"""
    from datetime import timedelta

    from sqlalchemy import func, update

    from coreman.core.bus import outbox
    from coreman.core.db.models import OutboxItem
    from coreman.runtime.gateway_feishu.reactions import RECEIVED, received_key

    async def lag() -> float:
        body = (await render(make_session_factory(db_engine))).decode()
        return next(
            sample.value
            for family in text_string_to_metric_families(body)
            for sample in family.samples
            if sample.name == "coreman_outbox_lag_seconds"
        )

    async def add_hour_old(key: str, payload: dict) -> None:
        item = await outbox.add(
            db_session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=key,
            target={"chat_id": "oc_1", "message_id": "om_1"},
            payload=payload,
        )
        await db_session.execute(
            update(OutboxItem)
            .where(OutboxItem.id == item.id)
            .values(created_at=func.now() - timedelta(hours=1))
        )
        await db_session.commit()

    bot = await _bot(db_session)
    await add_hour_old(received_key(bot.id, "om_1"), {RECEIVED: {"task": 1}})
    assert await lag() == 0
    await add_hour_old("77:send:final", {"markdown": "answer"})
    assert await lag() >= 3600
